from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Workshop, WorkshopNotifier
from .notifier import WorkshopCodeAuthentication, build_feed, is_online, sound_options, touch_last_seen


def can_manage_notifier(user, workshop: Workshop) -> bool:
    """Kierownik warsztatu (ur_owner swojego warsztatu) albo administrator UR."""
    if user.is_superuser or user.groups.filter(name='ur_admin').exists():
        return True
    if not user.groups.filter(name='ur_owner').exists():
        return False
    return workshop.owner_id == user.id or workshop.workshopparticipant.filter(user=user).exists()


class WorkshopNotifierSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = WorkshopNotifier
        fields = ['sound']


class WorkshopNotifierView(APIView):
    """Panel kierownika: kod do conf.json, dźwięk powiadomienia, ostatni kontakt aplikacji."""
    permission_classes = [IsAuthenticated]

    def get_notifier(self, workshop_id) -> WorkshopNotifier:
        workshop = get_object_or_404(Workshop, pk=workshop_id)
        if not can_manage_notifier(self.request.user, workshop):
            raise PermissionDenied('Powiadomieniami zarządza kierownik warsztatu lub administrator.')
        notifier = WorkshopNotifier.objects.filter(workshop=workshop).first()
        if notifier is None:
            # Kod powstaje przy pierwszym otwarciu panelu – kierownik od razu może go wpisać do aplikacji
            with transaction.atomic():
                notifier = WorkshopNotifier(workshop=workshop)
                notifier.regenerate_code()
                notifier.save()
        return notifier

    @staticmethod
    def payload(notifier: WorkshopNotifier) -> dict:
        return {
            'workshop': notifier.workshop.name,
            'code': notifier.code,
            'sound': notifier.sound,
            'sounds': sound_options(),
            'last_seen_at': notifier.last_seen_at.isoformat() if notifier.last_seen_at else None,
            'last_hostname': notifier.last_hostname,
            'last_ip': notifier.last_ip,
            'online': is_online(notifier),
        }

    def get(self, request, workshop_id):
        return Response(self.payload(self.get_notifier(workshop_id)))

    def patch(self, request, workshop_id):
        notifier = self.get_notifier(workshop_id)
        serializer = WorkshopNotifierSettingsSerializer(notifier, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(self.payload(notifier))


class WorkshopNotifierRegenerateView(WorkshopNotifierView):
    """Nowy kod – stary przestaje działać od razu, aplikacje trzeba przestawić na nowy."""

    def post(self, request, workshop_id):
        notifier = self.get_notifier(workshop_id)
        notifier.regenerate_code()
        notifier.save(update_fields=['code', 'updated_at'])
        return Response(self.payload(notifier), status=status.HTTP_200_OK)


class NotifierFeedView(APIView):
    """Aplikacja w zasobniku: nowe awarie warsztatu po ?after=<id> (kod w X-Workshop-Code)."""
    authentication_classes = [WorkshopCodeAuthentication]
    permission_classes = []

    def get(self, request):
        notifier: WorkshopNotifier = request.auth
        raw_after = request.query_params.get('after', '').strip()
        after = int(raw_after) if raw_after.isdigit() else None

        # REMOTE_ADDR – w sieci lokalnej bez proxy to faktyczny adres komputera
        touch_last_seen(notifier, request.META.get('REMOTE_ADDR'), request.headers.get('X-Client-Host', ''))
        return Response(build_feed(notifier, after))
