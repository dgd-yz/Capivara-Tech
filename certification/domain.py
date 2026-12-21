from .models import Certificate, CertificationSettings, InstructorTemplate, SpeakerTemplate
from .names import format_person_name


def role_text(role):
    """Texto padrão de cada tipo de certificado."""
    texts = {Certificate.SPEAKER: SpeakerTemplate, Certificate.INSTRUCTOR: InstructorTemplate}
    return texts.get(role) or CertificationSettings.get_solo().default_text


def _normalized(text):
    return " ".join(text.replace("&nbsp;", " ").replace("\xa0", " ").split())


def is_default_text(text):
    """O texto é o padrão de algum tipo (o editor do admin pode mexer só nos espaços)."""
    defaults = {_normalized(role_text(role)) for role, _ in Certificate.ROLE_CHOICES}
    return _normalized(text) in defaults


def certificate_create(participant_name, participant_email, activity, workload, role=Certificate.PARTICIPANT):
    participant_name = format_person_name(participant_name)
    cs = CertificationSettings.get_solo()
    location = cs.default_location
    certifier_name = cs.default_certifier_name
    certifier_position = cs.default_certifier_position
    text = role_text(role)

    certificates = Certificate.objects.filter(
        participant_name=participant_name,
        participant_email=participant_email,
        activity=activity,
        role=role,
    )

    if len(certificates) == 0:
        ce = Certificate.objects.create(
            participant_name=participant_name,
            participant_email=participant_email,
            activity=activity,
            workload=workload,
            role=role,
            location=location,
            certifier_name=certifier_name,
            certifier_position=certifier_position,
            text=text,
            background_image=cs.default_background_image.name,
        )
        return ce
    return certificates[0]
