from datetime import date, timedelta
from unittest.mock import patch
import pytest
from django.core.cache import cache
from django.utils import timezone
from ai_assistant.models import PdfTextTranslation
from ai_assistant.pdf_translation import ensure_sources, load_pdf_translations, source, validate_saved_translation
from ai_assistant.tasks import translate_pending_pdf_texts, backfill_pdf_translations, quota_key
from ai_assistant.client import AiAssistantClient
from ai_assistant.exceptions import PdfTranslationPending, PdfTranslationDeferred, InvalidModelResponse
from ai_assistant.pdf_sources import instance_sources, NAMESPACE
from reservation.models import HiltonReport

def make_project():
    return HiltonReport.objects.create(start_date=date(2026,1,1),end_date=date(2026,1,31))

pytestmark = pytest.mark.django_db

@pytest.fixture(autouse=True)
def preparation_settings(settings):
    settings.AI_PDF_TRANSLATION_ENABLED = True
    settings.CELERY_TASK_ALWAYS_EAGER = False
    cache.clear()
    with patch("ai_assistant.pdf_translation.dispatch_pending") as dispatch, patch.object(translate_pending_pdf_texts, "apply_async"):
        yield dispatch


def test_new_or_edited_pdf_text_never_uses_an_old_cached_value():
    spec = source("Livrer avant midi")
    ensure_sources("casa_di_lusso", [spec], ["en"], dispatch=False)
    with pytest.raises(PdfTranslationPending):
        load_pdf_translations("casa_di_lusso", [spec], "en")
    PdfTextTranslation.objects.update(
        status="ready", translated_text="Deliver before noon"
    )
    with patch.object(AiAssistantClient, "translate_many") as model:
        assert (
            load_pdf_translations("casa_di_lusso", [spec], "en")[spec.text]
            == "Deliver before noon"
        )
    model.assert_not_called()
    with pytest.raises(PdfTranslationPending):
        load_pdf_translations("casa_di_lusso", [source("Livrer après midi")], "en")
    with pytest.raises(PdfTranslationPending):
        load_pdf_translations("blueline", [spec], "en")


def test_worker_persists_valid_text_and_rejects_broken_layout():
    spec = source("• Livrer 120*120cm.\n• Marbre non compris.")
    ensure_sources("casa_di_lusso", [spec], ["en"], dispatch=False)
    with patch.object(
        AiAssistantClient,
        "translate_many",
        return_value={spec.text: "• Deliver 120*120cm.\n• Marble not included."},
    ) as client:
        translate_pending_pdf_texts()
    assert PdfTextTranslation.objects.get().status == "ready"
    assert client.call_args.kwargs["context"] == "report_pdf"
    row = PdfTextTranslation.objects.get()
    for broken in [
        "Deliver 120*120cm. Marble not included.",
        "• Deliver 120x120cm.\n• Marble not included.",
        "• Deliver 120*120cm.\n• Marble included.",
    ]:
        with pytest.raises(InvalidModelResponse):
            validate_saved_translation(row, broken)


def test_quota_deadlines_do_not_extend_and_foreground_can_use_reserved_capacity():
    from rest_framework.exceptions import Throttled

    ensure_sources(
        "casa_di_lusso",
        [source("Chaise en bois")],
        ["en"],
        priority=100,
        dispatch=False,
    )
    with patch.object(
        AiAssistantClient, "translate_many", side_effect=Throttled(wait=60)
    ):
        translate_pending_pdf_texts()
    deadline = cache.get(quota_key(100))
    ensure_sources(
        "casa_di_lusso", [source("Table en bois")], ["en"], priority=100, dispatch=False
    )
    for _ in range(10):
        translate_pending_pdf_texts()
    assert cache.get(quota_key(100)) == deadline
    ensure_sources(
        "casa_di_lusso", [source("Lampe en bois")], ["en"], priority=0, dispatch=False
    )
    with patch.object(
        AiAssistantClient,
        "translate_many",
        return_value={"Lampe en bois": "Wooden lamp"},
    ):
        translate_pending_pdf_texts()
    assert PdfTextTranslation.objects.get(source_text="Lampe en bois").status == "ready"
    assert not PdfTextTranslation.objects.exclude(attempts=0).exists()


def test_quota_deferred_pdf_does_not_wait_for_sync_translation():
    spec = source("Livrer avant midi")
    ensure_sources("casa_di_lusso", [spec], ["en"], priority=0, dispatch=False)
    PdfTextTranslation.objects.update(
        last_error="ai_gateway_throttled", available_at=timezone.now() + timedelta(seconds=60)
    )
    with pytest.raises(PdfTranslationDeferred):
        load_pdf_translations("casa_di_lusso", [spec], "en")


def test_worker_recovers_legacy_quota_wait():
    spec = source("Livrer avant midi")
    ensure_sources("casa_di_lusso", [spec], ["en"], priority=0, dispatch=False)
    postponed = timezone.now() + timedelta(hours=6)
    PdfTextTranslation.objects.update(last_error="ai_rate_limited", available_at=postponed)
    cache.set("pdf-translation-quota:foreground", postponed.timestamp(), 21600)
    with patch.object(
        AiAssistantClient, "translate_many", return_value={spec.text: "Deliver before noon"}
    ):
        translate_pending_pdf_texts()
    assert load_pdf_translations("casa_di_lusso", [spec], "en") == {spec.text: "Deliver before noon"}



def test_save_is_durable_and_async(django_capture_on_commit_callbacks, preparation_settings):
    with patch.object(AiAssistantClient, "translate_many") as model, django_capture_on_commit_callbacks(execute=True):
        project = make_project()
        project.cost_period_label = "• Marbre non compris.\n  • Pose 120*120cm."
        project.save(update_fields=["cost_period_label"])
        assert PdfTextTranslation.objects.filter(source_text=project.cost_period_label).count() == 2
        preparation_settings.assert_not_called()
    preparation_settings.assert_called_once()
    model.assert_not_called()
    project.refresh_from_db()
    assert "Marbre non compris" in project.cost_period_label


def test_save_rollback_removes_translation_rows(django_capture_on_commit_callbacks, preparation_settings):
    from django.db import transaction
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(ValueError), transaction.atomic():
            project = make_project()
            project.cost_period_label = "Notes annulées"
            project.save(update_fields=["cost_period_label"])
            raise ValueError("rollback")
    assert not PdfTextTranslation.objects.exists()
    preparation_settings.assert_not_called()


def test_backfill_is_bounded_idempotent(settings):
    settings.AI_PDF_TRANSLATION_ENABLED = False
    project = make_project()
    project.cost_period_label = "Contenu historique"
    project.save(update_fields=["cost_period_label"])
    settings.AI_PDF_TRANSLATION_ENABLED = True
    with patch.object(backfill_pdf_translations, "apply_async") as next_job, patch.object(translate_pending_pdf_texts, "delay"):
        assert backfill_pdf_translations()["scanned"] == 1
        backfill_pdf_translations()
    assert PdfTextTranslation.objects.count() == 2
    assert set(PdfTextTranslation.objects.values_list("priority", flat=True)) == {100}
    assert next_job.call_args.kwargs["kwargs"]["model_index"] == 1



def test_bulk_manual_lines_are_prepared_and_money_is_untouched(django_capture_on_commit_callbacks):
    from reservation.views import HiltonReportBaseView
    report = make_project()
    with patch.object(AiAssistantClient, "translate_many") as model, django_capture_on_commit_callbacks(execute=True):
        HiltonReportBaseView._replace_manual_lines(report, [{"line_type":"cost", "description":"• Frais 25 MAD.\n• Nettoyage.", "amount":25}])
    model.assert_not_called()
    assert PdfTextTranslation.objects.filter(source_text="• Frais 25 MAD.\n• Nettoyage.").count() == 2
    assert report.manual_lines.get().amount == 25


def test_print_preflight_reads_cache_only_and_queues_missing_text():
    from rest_framework.test import APIClient
    from account.models import CustomUser
    from django.urls import reverse
    client=APIClient();client.force_authenticate(CustomUser.objects.create_user(email="cache@test.com",password="test"))
    payload={"texts":["Nettoyage", ""],"target_language":"en"}
    with patch.object(AiAssistantClient,"translate_many") as model:
        response=client.post(reverse("ai_assistant:translate"),payload,format="json")
        assert response.status_code==409
        PdfTextTranslation.objects.filter(language="en").update(status="ready",translated_text="Cleaning")
        response=client.post(reverse("ai_assistant:translate"),payload,format="json")
        assert response.data=={"translations":["Cleaning", ""]}
    model.assert_not_called()


def test_daily_quota_retry_is_preserved(settings):
    from urllib.error import HTTPError
    from rest_framework.exceptions import Throttled
    settings.AI_ASSISTANT_ENABLED=True
    settings.AI_ASSISTANT_SERVICE_NAME="reservation"
    settings.AI_ASSISTANT_SERVICE_SECRET="test"
    with patch("ai_assistant.client.request.urlopen",side_effect=HTTPError("private",429,"limited",{"Retry-After":"86400"},None)):
        with pytest.raises(Throttled) as caught:
            AiAssistantClient().assist(action="fix_grammar",text="Texte")
    assert caught.value.wait==86400



def test_french_pdf_uses_original_source_before_reading_translation_rows():
    value = "Location STORE N° 42"
    with patch.object(PdfTextTranslation.objects, "filter") as lookup:
        assert load_pdf_translations("casa_di_lusso", [source(value)], "fr") == {value: value}

    lookup.assert_not_called()
