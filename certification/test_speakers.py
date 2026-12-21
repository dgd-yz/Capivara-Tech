from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import Speaker, Workshop

from .domain import certificate_create
from .email import build_certificate_mail
from .models import Certificate, CertificationSettings


@override_settings(STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
})
class SpeakerCertificateTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("chefe", "c@example.com", None))
        self.workshop = Workshop.objects.create(code="97", name="Oficina de Python", workload=6)
        self.instructor = Speaker.objects.create(name="JOÃO DIAS", email="Joao@Example.com")
        self.workshop.speakers.add(self.instructor)
        self.speaker = Speaker.objects.create(
            name="Eduardo Neri", talk="Introdução a AWS", talk_workload=2, email="edu@example.com"
        )

    def generate(self, *speakers):
        return self.client.post(reverse("admin:core_speaker_changelist"), {
            "action": "create_certificates", "_selected_action": [s.pk for s in speakers],
        }, follow=True)

    def render_html(self, certificate):
        with patch("certification.views.HTML") as html:
            html.return_value.write_pdf.return_value = b"%PDF-fake"
            self.client.get(certificate.get_absolute_url())
        return html.call_args.kwargs["string"]

    def test_instructor_gets_the_workshop_workload(self):
        self.assertContains(self.generate(self.instructor), "1 certificado gerado.")
        certificate = Certificate.objects.get()
        self.assertEqual(
            (certificate.participant_name, certificate.participant_email, certificate.role, certificate.activity, certificate.workload),
            ("João Dias", "joao@example.com", Certificate.INSTRUCTOR, "Oficina de Python", 6),
        )
        html = self.render_html(certificate)
        self.assertIn("ministrou o minicurso <strong>Oficina de Python</strong>", html)
        self.assertIn("6&nbsp;horas", html)
        self.assertIn('<div class="subtitle">de ministrante</div>', html)

    def test_speaker_certificate_names_the_talk(self):
        self.generate(self.speaker)
        certificate = Certificate.objects.get(role=Certificate.SPEAKER)
        html = self.render_html(certificate)
        self.assertIn("ministrou a palestra <strong>“Introdução a AWS”</strong>", html)
        self.assertIn("2&nbsp;horas", html)
        self.assertIn('<div class="subtitle">de palestrante</div>', html)
        certificate.workload = 1
        certificate.save()
        self.assertIn("1&nbsp;hora</strong>", self.render_html(certificate))

    def test_generating_twice_does_not_duplicate(self):
        self.generate(self.instructor, self.speaker)
        response = self.generate(self.instructor, self.speaker)
        self.assertContains(response, "0 certificados gerados. 2 já existente(s), sem alteração.")
        self.assertEqual(Certificate.objects.count(), 2)

    def test_incomplete_records_are_reported(self):
        no_email = Speaker.objects.create(name="Sem Email", talk="Tema", talk_workload=1)
        no_hours = Speaker.objects.create(name="Sem Horas", talk="Tema", email="h@example.com")
        nothing = Speaker.objects.create(name="Sem Nada", email="n@example.com")
        response = self.generate(no_email, no_hours, nothing)
        self.assertContains(response, "Sem Email (falta e-mail)")
        self.assertContains(response, "Sem Horas (falta carga horária da palestra)")
        self.assertContains(response, "Sem Nada (falta minicurso ligado ou dados da palestra)")
        self.assertFalse(Certificate.objects.exists())

    def test_same_person_can_have_participant_and_instructor_certificates(self):
        certificate_create("João Dias", "joao@example.com", "Oficina de Python", 6)
        self.generate(self.instructor)
        self.assertEqual(Certificate.objects.count(), 2)
        response = self.client.post(reverse("certificates"), {"email": "joao@example.com"})
        self.assertContains(response, "Certificado: Oficina de Python (6 horas)")
        self.assertContains(response, "Certificado de ministrante: Oficina de Python (6 horas)")

    def test_emails_say_who_ministered(self):
        self.generate(self.instructor, self.speaker)
        mail = build_certificate_mail(Certificate.objects.get(role=Certificate.INSTRUCTOR), "https://x.example")
        html = mail.alternatives[0][0]
        self.assertIn("certificado de ministrante do minicurso Oficina de Python", mail.subject)
        self.assertIn("ministrou um minicurso no", html)
        self.assertNotIn("Participante", html + mail.body)
        mail = build_certificate_mail(Certificate.objects.get(role=Certificate.SPEAKER), "https://x.example")
        self.assertIn("certificado de palestrante", mail.subject)
        self.assertIn("Seu certificado pela palestra Introdução a AWS", mail.body)

    def test_admin_form_swaps_the_default_text_but_keeps_a_custom_one(self):
        cs = CertificationSettings.get_solo()
        data = {
            "role": Certificate.INSTRUCTOR, "participant_name": "Ana", "participant_email": "a@example.com",
            "activity": "Oficina de Python", "workload": 6, "location": "SRN", "certifier_name": "F",
            "certifier_position": "C", "text": cs.default_text.replace("&nbsp;", "\xa0"),
        }
        url = reverse("admin:certification_certificate_add")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertIn("ministrou o minicurso", Certificate.objects.get().text)
        self.client.post(url, {**data, "participant_name": "Bia", "text": "<p>texto próprio</p>"})
        self.assertEqual(Certificate.objects.get(participant_name="Bia").text, "<p>texto próprio</p>")

    def test_speaker_email_is_not_public(self):
        self.assertNotContains(self.client.get(reverse("home")), "edu@example.com")
