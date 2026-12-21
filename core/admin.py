from django.contrib import admin, messages
from django.contrib.admin.views.main import IncorrectLookupParameters
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.template.response import TemplateResponse
from django.urls import path
from django.utils import timezone
from django.utils.html import format_html, mark_safe
from django.utils.translation import ngettext

from solo.admin import SingletonModelAdmin

from certification.domain import certificate_create
from certification.models import Certificate
from core.attendance import build_attendance_pdf, workshop_activity
from core.check_in_import import AMBIGUOUS, EXACT, MISSING, SIMILAR, CheckInImportForm, match_names
from core.forms import RegistrationAdminForm
from core.event_config import get_event_config
from core.labels import LabelPrintForm, build_labels_pdf
from core.models import (
    EmailSettings,
    EventDay,
    Image,
    Registration,
    ScheduleItem,
    Speaker,
    Sponsor,
    Workshop,
    Workshops,
    get_all_workshops_choices,
)
from core.tasks import send_registration_email
from core import task_admin  # noqa: F401 - registra o histórico e os detalhes das tasks


class WorkshopFilter(admin.SimpleListFilter):
    title = "Minicurso"
    parameter_name = "workshop__exact"

    def lookups(self, request, model_admin):
        return get_all_workshops_choices()

    def queryset(self, request, queryset):
        if self.value() is None:
            return queryset
        return queryset.filter(workshop=self.value())


@admin.register(EmailSettings)
class EmailSettingsAdmin(SingletonModelAdmin):
    fieldsets = (
        ("Formulário de contato", {"fields": ("contact_recipient",)}),
        ("Ao realizar a inscrição", {"fields": ("received_subject", "received_body")}),
        ("Ao confirmar no admin", {"fields": ("confirmed_subject", "confirmed_body")}),
    )


@admin.register(Registration)
class RegistrationAdmin(admin.ModelAdmin):
    form = RegistrationAdminForm

    list_display = (
        "full_name",
        "created_at",
        "confirmated",
        "checked_in",
    )

    list_editable = ("checked_in",)

    list_filter = (
        "confirmated",
        "checked_in",
        "activity",
        WorkshopFilter,
        "organization",
    )

    search_fields = (
        "full_name",
        "entity",
    )

    actions = [
        "confirm_registration",
        "mark_checked_in",
        "undo_check_in",
        "resend_registration_email",
        "create_certificate",
        "create_certificate_workshop",
    ]

    change_list_template = "admin/core/registration/change_list.html"

    def get_urls(self):
        custom_urls = [
            path("etiquetas/", self.admin_site.admin_view(self.labels_view), name="core_registration_labels"),
            path(
                "lista-de-frequencia/",
                self.admin_site.admin_view(self.attendance_list_view),
                name="core_registration_attendance",
            ),
            path(
                "importar-credenciamento/",
                self.admin_site.admin_view(self.check_in_import_view),
                name="core_registration_check_in_import",
            ),
        ]
        return custom_urls + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra_context = {**(extra_context or {}), "can_import_check_in": self.has_change_permission(request)}
        return super().changelist_view(request, extra_context=extra_context)

    def check_in_import_view(self, request):
        """Marca como credenciados, de uma vez, os nomes de quem assinou a folha de frequência.

        1º passo: compara os nomes com as inscrições e mostra a prévia (nada é gravado).
        2º passo: credencia só as inscrições marcadas na prévia.
        """
        if not self.has_change_permission(request):
            raise PermissionDenied
        context = {
            **self.admin_site.each_context(request), "opts": self.model._meta,
            "title": "Importar credenciamento",
        }
        form = CheckInImportForm(request.POST or None)
        if request.method != "POST" or not form.is_valid():
            return TemplateResponse(request, "admin/core/registration/check_in_import.html", {**context, "form": form})

        rows = match_names(form.cleaned_data["names"], form.registrations())
        if request.POST.get("step") != "apply":
            groups = [
                (EXACT, "Encontrados", "Nome igual ao da inscrição. Já vêm marcados."),
                (AMBIGUOUS, "Mais de uma inscrição com o mesmo nome", "Marque a inscrição certa."),
                (SIMILAR, "Parecidos", "Nome escrito de outro jeito. Confira e marque se for a mesma pessoa."),
                (MISSING, "Não encontrados", "Sem inscrição parecida nesta lista."),
            ]
            return TemplateResponse(request, "admin/core/registration/check_in_import.html", {
                **context, "form": form, "preview": True,
                "groups": [(key, label, hint, [r for r in rows if r.status == key]) for key, label, hint in groups],
            })

        allowed = {r.pk for row in rows for r, _ in row.candidates}
        selected = {int(pk) for pk in request.POST.getlist("registration") if pk.isdigit()} & allowed
        with transaction.atomic():
            chosen = Registration.objects.filter(pk__in=selected)
            already = chosen.filter(checked_in=True).count()
            updated = chosen.filter(checked_in=False).update(checked_in=True)
        unmarked = [row.name for row in rows if not any(r.pk in selected for r, _ in row.candidates)]
        message = ngettext(
            "%d inscrição marcada como credenciada.", "%d inscrições marcadas como credenciadas.", updated,
        ) % updated
        if already:
            message += " " + ngettext(
                "%d já estava credenciada.", "%d já estavam credenciadas.", already,
            ) % already
        self.message_user(request, message, messages.SUCCESS)
        return TemplateResponse(request, "admin/core/registration/check_in_import.html", {
            **context, "form": CheckInImportForm(initial={"scope": form.cleaned_data["scope"]}),
            "done": True, "updated": updated, "already": already, "unmarked": unmarked,
        })

    def labels_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        # Mantém os filtros da listagem; nunca amplia a seleção em caso de erro.
        try:
            registrations = self.get_changelist_instance(request).get_queryset(request).filter(confirmated=True)
        except IncorrectLookupParameters:
            return HttpResponse("Filtros inválidos. Volte à listagem de inscrições.", status=400)
        total = registrations.count()
        form = LabelPrintForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            if total:
                response = HttpResponse(build_labels_pdf(registrations, form.cleaned_data), content_type="application/pdf")
                response["Content-Disposition"] = 'inline; filename="etiquetas-crachas.pdf"'
                return response
            form.add_error(None, "Nenhuma inscrição confirmada para imprimir.")
        return TemplateResponse(request, "admin/core/registration/labels.html", {
            **self.admin_site.each_context(request), "opts": self.model._meta,
            "title": "Imprimir etiquetas para crachás", "form": form,
            "total": total, "sheets": (total + 14) // 15,
        })

    def attendance_list_view(self, request):
        """PDF de lista de frequência com as inscrições confirmadas da listagem (respeita filtros e busca)."""
        if not self.has_view_permission(request):
            raise PermissionDenied

        try:
            registrations = self.get_changelist_instance(request).get_queryset(request)
        except IncorrectLookupParameters:
            registrations = self.get_queryset(request)
        registrations = registrations.filter(confirmated=True)

        activity = workshop_activity(request.GET.get("workshop__exact", ""))
        pdf = build_attendance_pdf(registrations, activity=activity)

        filename = f"lista-de-frequencia-{timezone.localdate():%Y-%m-%d}.pdf"
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{filename}"'
        return response

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            was_confirmed = change and Registration.objects.filter(
                pk=obj.pk, confirmated=True
            ).exists()
            super().save_model(request, obj, form, change)
            if obj.confirmated and not was_confirmed:
                send_registration_email.enqueue(obj.pk, "confirmed")

    @admin.action(description="Confirmar Inscrição")
    def confirm_registration(self, request, queryset):
        with transaction.atomic():
            participants = list(queryset.select_for_update().filter(confirmated=False))
            updated = len(participants)
            Registration.objects.filter(pk__in=[p.pk for p in participants]).update(confirmated=True)
            for participant in participants:
                send_registration_email.enqueue(participant.pk, "confirmed")

        self.message_user(
            request,
            ngettext(
                "%d Inscrição Confirmada com Sucesso",
                "%d Inscrições Confirmadas com Sucesso",
                updated,
            )
            % updated,
            messages.SUCCESS,
        )

    @admin.action(description="Reenviar email de inscrição (conforme status atual)")
    def resend_registration_email(self, request, queryset):
        with transaction.atomic():
            count = 0
            for participant in queryset:
                kind = "confirmed" if participant.confirmated else "received"
                send_registration_email.enqueue(participant.pk, kind)
                count += 1
        self.message_user(request, f"{count} email(s) colocado(s) na fila de envio.", messages.SUCCESS)

    @admin.action(description="Marcar como credenciado", permissions=["change"])
    def mark_checked_in(self, request, queryset):
        updated = queryset.filter(checked_in=False).update(checked_in=True)
        self.message_user(
            request,
            ngettext("%d inscrição marcada como credenciada.", "%d inscrições marcadas como credenciadas.", updated) % updated,
            messages.SUCCESS,
        )

    @admin.action(description="Desfazer credenciamento", permissions=["change"])
    def undo_check_in(self, request, queryset):
        updated = queryset.filter(checked_in=True).update(checked_in=False)
        self.message_user(
            request,
            ngettext("Credenciamento desfeito para %d inscrição.", "Credenciamento desfeito para %d inscrições.", updated) % updated,
            messages.SUCCESS,
        )

    def certificate_result_message(self, request, processed, ineligible, without_workshop=0):
        message = ngettext(
            "%d participante elegível processado.",
            "%d participantes elegíveis processados.",
            processed,
        ) % processed
        if ineligible:
            message += " " + ngettext(
                "%d inscrição ignorada por falta de credenciamento.",
                "%d inscrições ignoradas por falta de credenciamento.",
                ineligible,
            ) % ineligible
        if without_workshop:
            message += " " + ngettext(
                "%d inscrição ignorada por não ter minicurso.",
                "%d inscrições ignoradas por não terem minicurso.",
                without_workshop,
            ) % without_workshop
        self.message_user(
            request, message,
            messages.WARNING if ineligible or without_workshop or not processed else messages.SUCCESS,
        )

    @admin.action(description="Gerar Certificado de Participação do Evento (Geral)", permissions=["change"])
    def create_certificate(self, request, queryset):
        event = get_event_config()
        # Quem foi credenciado esteve no evento, mesmo que tenha se inscrito na hora
        # e a inscrição nunca tenha sido confirmada.
        qs = queryset.filter(checked_in=True)
        participants_size = len(qs)
        ineligible = queryset.count() - participants_size
        participants = qs.all()
        for participant in participants:
            participant_name = participant.full_name
            participant_email = participant.email
            activity = event["name"]
            workload = event["workload"]
            certificate_create(participant_name, participant_email, activity, workload)

        self.certificate_result_message(request, participants_size, ineligible)

    @admin.action(
        description="Gerar Certificado de Participação nos Minicursos do Evento",
        permissions=["change"],
    )
    def create_certificate_workshop(self, request, queryset):
        eligible = queryset.filter(checked_in=True)
        ineligible = queryset.count() - eligible.count()
        without_workshop = eligible.filter(workshop=Workshops.NONE).count()
        qs = eligible.filter(~Q(workshop=Workshops.NONE))
        participants_size = len(qs)
        participants = qs.all()
        for participant in participants:
            participant_name = participant.full_name
            participant_email = participant.email
            activity = participant.get_workshop_name()
            workload = Workshop.objects.get(code=participant.workshop).workload
            certificate_create(participant_name, participant_email, activity, workload)

        self.certificate_result_message(request, participants_size, ineligible, without_workshop)


@admin.register(Image)
class ImageAdmin(admin.ModelAdmin):
    list_display = ("title",)
    search_fields = ("title",)
    readonly_fields = ("image_tag",)

    def image_tag(self, obj):
        return mark_safe(f"<img src='{obj.picture.url}' width='100%' />")

    image_tag.short_description = "Pré Visualização"
    image_tag.allow_tags = True


@admin.register(Speaker)
class SpeakerAdmin(admin.ModelAdmin):
    list_display = ("photo_thumb", "name", "session_role", "email", "talk_workload", "order", "published")
    list_display_links = ("photo_thumb", "name")
    list_editable = ("email", "talk_workload", "order", "published")
    actions = ("create_certificates",)
    list_filter = ("published",)
    search_fields = ("name", "role", "session", "talk")
    readonly_fields = ("photo_preview",)
    fieldsets = (
        ("Identificação", {"fields": ("name", "session", "role", "talk")}),
        ("Perfil", {"fields": ("bio", "photo", "photo_preview")}),
        ("Certificado", {"fields": ("email", "talk_workload")}),
        ("Exibição no site", {"fields": ("order", "published")}),
    )

    @admin.action(description="Gerar certificado de palestrante / ministrante de minicurso", permissions=["change"])
    def create_certificates(self, request, queryset):
        """Um certificado por minicurso ministrado (com a carga horária dele) e um pela palestra."""
        before = Certificate.objects.count()
        processed, pending = 0, []
        for speaker in queryset.prefetch_related("workshops"):
            workshops = list(speaker.workshops.all())
            has_talk = bool(speaker.talk or speaker.talk_workload)
            missing = []
            if not speaker.email:
                missing.append("e-mail")
            if has_talk and not speaker.talk:
                missing.append("tema da palestra")
            if has_talk and not speaker.talk_workload:
                missing.append("carga horária da palestra")
            if not has_talk and not workshops:
                missing.append("minicurso ligado ou dados da palestra")
            if missing:
                pending.append(f"{speaker.name} (falta {', '.join(missing)})")
            if not speaker.email:
                continue
            email = speaker.email.strip().lower()
            for workshop in workshops:
                certificate_create(speaker.name, email, workshop.name, workshop.workload, Certificate.INSTRUCTOR)
                processed += 1
            if speaker.talk and speaker.talk_workload:
                certificate_create(speaker.name, email, speaker.talk, speaker.talk_workload, Certificate.SPEAKER)
                processed += 1
        created = Certificate.objects.count() - before
        message = ngettext("%d certificado gerado.", "%d certificados gerados.", created) % created
        if processed > created:
            message += f" {processed - created} já existente(s), sem alteração."
        self.message_user(request, message, messages.SUCCESS if processed else messages.WARNING)
        if pending:
            self.message_user(request, "Cadastro incompleto: " + "; ".join(pending) + ".", messages.WARNING)

    @admin.display(description="Foto")
    def photo_thumb(self, obj):
        if not obj.photo:
            return "—"
        return format_html(
            '<img src="{}" alt="" style="width:44px;height:44px;object-fit:cover;'
            'object-position:center top;border-radius:50%">',
            obj.photo.url,
        )

    @admin.display(description="Sessão e cargo")
    def session_role(self, obj):
        return obj.label

    @admin.display(description="Pré-visualização")
    def photo_preview(self, obj):
        if not obj.photo:
            return "Nenhuma foto enviada."
        return format_html(
            '<img src="{}" alt="" style="width:180px;height:180px;object-fit:cover;'
            'object-position:center top;border-radius:12px">',
            obj.photo.url,
        )


@admin.register(Sponsor)
class SponsorAdmin(admin.ModelAdmin):
    list_display = (
        "logo_thumb",
        "name",
        "subtitle",
        "tier_label",
        "amount",
        "is_master",
        "published",
    )
    list_display_links = ("logo_thumb", "name")
    list_editable = ("amount", "published")
    list_filter = ("is_master", "published")
    search_fields = ("name", "subtitle")
    readonly_fields = ("logo_preview",)
    fieldsets = (
        ("Identificação", {"fields": ("name", "subtitle", "logo", "logo_preview", "website")}),
        ("Patrocínio", {"fields": ("amount", "is_master")}),
        ("Exibição no site", {"fields": ("published",)}),
    )

    @admin.display(description="Logo")
    def logo_thumb(self, obj):
        if not obj.logo:
            return "—"
        return format_html(
            '<img src="{}" alt="" style="height:36px;width:auto;max-width:90px;object-fit:contain;'
            'background:#fff;border-radius:6px;padding:3px">',
            obj.logo.url,
        )

    @admin.display(description="Faixa")
    def tier_label(self, obj):
        return obj.tier_label

    @admin.display(description="Pré-visualização")
    def logo_preview(self, obj):
        if not obj.logo:
            return "Nenhum logo enviado."
        return format_html(
            '<img src="{}" alt="" style="height:90px;width:auto;max-width:260px;object-fit:contain;'
            'background:#fff;border-radius:10px;padding:10px">',
            obj.logo.url,
        )


@admin.register(Workshop)
class WorkshopAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "instructors",
        "registered_count",
        "capacity",
        "order",
        "published",
    )
    list_display_links = ("code", "name")
    list_editable = ("capacity", "order", "published")
    search_fields = ("code", "name", "instructors")
    filter_horizontal = ("speakers",)

    def get_readonly_fields(self, request, obj=None):
        return ("code",) if obj else ()

    def has_delete_permission(self, request, obj=None):
        # inscrições guardam só o código: com inscritos, apagar deixaria essas
        # pessoas sem minicurso (para tirar do ar, desmarque "Exibir no site")
        if obj is not None and obj.registered:
            return False
        return super().has_delete_permission(request, obj)

    @admin.display(description="Inscritos")
    def registered_count(self, obj):
        return obj.registered


class ScheduleItemInline(admin.TabularInline):
    model = ScheduleItem
    extra = 1
    fields = ("start_time", "end_time", "title", "subtitle", "tag", "order", "published")


@admin.register(EventDay)
class EventDayAdmin(admin.ModelAdmin):
    list_display = ("date", "subtitle", "item_count", "published")
    list_display_links = ("date", "subtitle")
    list_editable = ("published",)
    inlines = [ScheduleItemInline]

    @admin.display(description="Itens")
    def item_count(self, obj):
        return obj.items.count()
