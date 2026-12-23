from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.roles import Role, has_role
from core.emails import lifetime
from teams import services as team_services
from teams.models import TeamMember
from teams.views import load_team

from . import services
from .models import Document, DocumentRequirement


class UploadForm(forms.Form):
    requirement = forms.IntegerField(widget=forms.HiddenInput)
    member = forms.IntegerField(required=False, widget=forms.HiddenInput)
    file = forms.FileField(error_messages={"required": "Choose a PDF file to upload."})


def pdf_response(file_field, filename):
    response = FileResponse(file_field.open("rb"), as_attachment=True, filename=filename,
                            content_type="application/pdf")
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


def _find_slot(slots, requirement_id, member_id):
    return next((s for s in slots if s.requirement.pk == requirement_id
                 and (s.member.pk if s.member else None) == member_id), None)


def _upload(request, team, *, via, link_member=None, staff=False):
    """Return the bound form, its requested slot, and the saved document, if any."""
    form = UploadForm(request.POST, request.FILES)
    valid = form.is_valid()
    data = form.cleaned_data
    member_id = data.get("member")
    if "member" in form.errors or (link_member and member_id not in (None, link_member.pk)):
        return form, None, None
    member = link_member
    if member is None and member_id is not None:
        member = next((person for person in team.members.all() if person.pk == member_id), None)
        if member is None:
            return form, None, None
    admitted_at = None if staff else timezone.now()
    slot = services.upload_slot(
        team, data.get("requirement"), member, via_link=link_member is not None, staff=staff, now=admitted_at,
    )
    document = None
    if valid and slot and slot.can_upload:
        try:
            document = services.store(
                team, slot.requirement, slot.member, data["file"], actor=request.user, via=via, admitted_at=admitted_at,
            )
        except ValidationError as exc:
            form.add_error("file", exc)
    return form, slot, document


def _retry_slot(attempted, slots, *, people):
    if attempted is None:
        return None, "Choose a document from this checklist and select the PDF again."
    member = attempted.member
    if member and not any(person.pk == member.pk and person.email == member.email for person in people):
        return None, "This person was removed from the team or their email changed."
    slot = _find_slot(slots, attempted.requirement.pk, member.pk if member else None)
    if slot is None:
        return None, "That document is no longer on this checklist."
    if slot.requirement.doc_type_id != attempted.requirement.doc_type_id:
        return None, "The requested document type changed. Choose a document from the updated checklist."
    if not slot.can_upload:
        return None, slot.upload_message
    return slot, None


# Captain, coach and staff ------------------------------------------------------------


def _team_document_access(user, team):
    if not user.is_authenticated:
        raise PermissionDenied
    member = bool(team_services.member_role_for(user, team))
    staff = services.is_document_staff(user, team)
    if not (member or staff or team_services.can_view_team(user, team)):
        raise PermissionDenied
    return member, staff


@login_required
def team_documents(request, team_id):
    user = request.user
    team = load_team(team_id)
    is_team_member, staff = _team_document_access(user, team)
    failed_form = failed_slot = upload_error = None
    if request.method == "POST":
        if not (is_team_member or staff):
            raise PermissionDenied
        via = Document.Via.TEAM if is_team_member else Document.Via.STAFF
        failed_form, attempted, document = _upload(request, team, via=via, staff=staff)
        if document:
            messages.success(request, f"Uploaded {attempted.label}: {document.original_name}.")
            return redirect("documents:team", team.team_id)

        # Re-read the roster, requirements, and user's request-cached staff scope.
        user = get_user(request)
        team = load_team(team_id)
        is_team_member, staff = _team_document_access(user, team)
    eligible = set()
    if is_team_member or staff:
        slots = services.upload_slots(team)
        for slot in slots:
            if slot.can_upload and slot.member and slot.member.kind == TeamMember.Kind.MEMBER:
                eligible.add(slot.member.pk)
            if staff:
                slot.can_upload = True
        if failed_form is not None:
            failed_slot, upload_error = _retry_slot(attempted, slots, people=team.members.all())
    else:
        slots = services.slots(team, types=services.visible_types(user, team))
        if failed_form is not None:
            upload_error = "You no longer have permission to upload documents for this team."
    return render(request, "documents/team.html", {
        "team": team,
        "slots": slots,
        "can_upload": any(slot.can_upload for slot in slots),
        "link_people": [m for m in team.roster if m.pk in eligible] if eligible else [],
        "failed_form": failed_form,
        "failed_slot": failed_slot,
        "upload_error": upload_error,
        "is_team_member": is_team_member,
        "can_view_admin_team": not is_team_member and has_role(user, Role.VIEWER, team.region),
        "link_lifetime": lifetime(settings.DOCUMENT_LINK_MAX_AGE),
    })


@login_required
@require_POST
def send_link(request, team_id, member_id):
    team = load_team(team_id)
    is_team_member, staff = _team_document_access(request.user, team)
    if not (is_team_member or staff):
        raise PermissionDenied
    member = get_object_or_404(TeamMember, team=team, pk=member_id, kind=TeamMember.Kind.MEMBER)
    try:
        services.send_upload_link(member, actor=request.user)
        messages.success(request, f"Sent an upload link to {member.email}.")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect("documents:team", team.team_id)


@login_required
def download(request, pk):
    document = get_object_or_404(Document.objects.select_related(
        "team__region", "doc_type", "member", "requirement__schedule__region"), pk=pk)
    if not services.can_view_document(request.user, document):
        raise PermissionDenied
    return pdf_response(document.file, document.download_name)


def template_download(request, pk):
    """Blank forms (e.g. an unsigned media release) aren't sensitive."""
    requirement = get_object_or_404(DocumentRequirement.objects.select_related("doc_type", "schedule__region"), pk=pk)
    if requirement.template:
        return pdf_response(requirement.template, f"{requirement.schedule.region} - {requirement.doc_type} (blank).pdf")
    if requirement.doc_type.template:
        return pdf_response(requirement.doc_type.template, f"{requirement.doc_type} (blank).pdf")
    raise Http404


# Students, through their upload link ------------------------------------------------------


def link_page(request, token):
    member = services.member_from_link_token(token)
    if member is None:
        return render(request, "documents/link_invalid.html", status=400)
    team = member.team
    failed_form = failed_slot = upload_error = None
    if request.method == "POST":
        failed_form, attempted, document = _upload(request, team, via=Document.Via.LINK, link_member=member)
        if document:
            messages.success(request, f"Uploaded {attempted.doc_type.name}: {document.original_name}.")
            return redirect("documents:link", token)

        member = services.member_from_link_token(token)
        if member is None:
            return render(request, "documents/link_invalid.html", status=400)
        team = member.team
    slots = services.upload_slots(team, member=member)
    if failed_form is not None:
        failed_slot, upload_error = _retry_slot(attempted, slots, people=(member,))
    return render(request, "documents/link.html", {
        "member": member,
        "team": team,
        "token": token,
        "slots": slots,
        "failed_form": failed_form,
        "failed_slot": failed_slot,
        "upload_error": upload_error,
        "can_upload": any(slot.can_upload for slot in slots),
    })


def link_download(request, token, pk):
    member = services.member_from_link_token(token)
    if member is None:
        raise PermissionDenied
    document = get_object_or_404(Document, pk=pk, member=member)
    return pdf_response(document.file, document.download_name)
