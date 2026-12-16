"""
Firmy zewnętrzne (Outsourcing) w BGS::DOC.

- Firma = jedno konto z rolą doc_external (login, email główny) + dodatkowe adresy bez konta.
  Konto powstaje i zmienia się tylko tutaj – w „Użytkownicy i role” roli Outsourcing nie da się nadać.
- Hasło firma ustawia sama przez „Nowy użytkownik / Zapomniałem hasła” (komputer firmy jest w sieci wewnętrznej).
  Reset i ponowne włączenie firmy zawsze wymagają ustawienia nowego hasła.
- Wyłączona firma: konto nie loguje się (is_active=False) i nie da się ustawić hasła
  (is_in_change_password=False), a twórcy nie widzą jej na liście.
- Maile do firm są suche – bez numeru, tytułu, opisu i linku (adresy firm mogą być prywatne).
"""
import re
import secrets
import string

from django.contrib.auth import get_user_model
from django.db import transaction
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from BGS.mailing import send_mail_async
from .models import ApprovalStep, DocumentVersion, ExternalCompany, ExternalCompanyEmail
from .permissions import IsDocAdmin
from .roles import EXTERNAL_SECTION, ROLE_EXTERNAL, set_user_doc_groups

User = get_user_model()

USERNAME_RE = re.compile(r'^[A-Za-z0-9._-]{3,30}$')
MAX_EXTRA_EMAILS = 50
NO_REPLY = 'Wiadomość automatyczna - prosimy nie odpowiadać.'


def _random_password() -> str:
    return ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))


def require_new_password(user) -> None:
    """Konto czeka na nowe hasło od firmy – do tego czasu nie loguje się."""
    user.set_password(_random_password())
    user.is_in_change_password = True
    user.is_active = False


def lock_account(user) -> None:
    """Wyłączona firma: bez logowania i bez możliwości ustawienia hasła przez „Nowy użytkownik”."""
    user.set_password(_random_password())
    user.is_in_change_password = False
    user.is_active = False


# --- Panel administratora ------------------------------------------------------

class ExternalCompanySerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    email = serializers.EmailField(source='user.email', read_only=True)
    extra_emails = serializers.SerializerMethodField()
    account = serializers.SerializerMethodField()

    class Meta:
        model = ExternalCompany
        fields = ['id', 'name', 'username', 'email', 'extra_emails', 'is_active', 'account', 'created_at']

    def get_extra_emails(self, obj):
        return [item.email for item in obj.extra_emails.all()]

    def get_account(self, obj):
        """Stan konta: active – hasło ustawione, waiting – czeka na hasło, locked – firma wyłączona."""
        if not obj.is_active:
            return 'locked'
        return 'waiting' if obj.user.is_in_change_password else 'active'


class ExternalCompanyWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=150)
    username = serializers.CharField(max_length=30)
    email = serializers.EmailField()
    extra_emails = serializers.ListField(child=serializers.EmailField(), required=False, default=list,
                                         max_length=MAX_EXTRA_EMAILS)
    is_active = serializers.BooleanField(required=False)

    def _company(self):
        return self.context.get('company')

    def validate_name(self, value):
        value = ' '.join(value.split())
        if not value:
            raise serializers.ValidationError('Podaj nazwę firmy.')
        queryset = ExternalCompany.objects.filter(name__iexact=value)
        if self._company():
            queryset = queryset.exclude(pk=self._company().pk)
        if queryset.exists():
            raise serializers.ValidationError('Firma o tej nazwie już istnieje.')
        return value

    def validate_username(self, value):
        value = value.strip()
        if not USERNAME_RE.match(value):
            raise serializers.ValidationError('Login: 3–30 znaków – litery bez polskich znaków, cyfry, kropka, _ lub -.')
        queryset = User.objects.filter(username__iexact=value)
        if self._company():
            queryset = queryset.exclude(pk=self._company().user_id)
        if queryset.exists():
            raise serializers.ValidationError('Ten login jest już zajęty.')
        return value

    def validate_email(self, value):
        return value.strip().lower()

    def validate_extra_emails(self, value):
        return sorted({email.strip().lower() for email in value if email.strip()})


class ExternalCompanyViewSet(mixins.ListModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin,
                             viewsets.GenericViewSet):
    """Firmy zewnętrzne – tylko administrator DOC. Bez usuwania: firma może mieć kroki w historii."""
    permission_classes = [IsDocAdmin]
    serializer_class = ExternalCompanySerializer
    http_method_names = ['get', 'post', 'patch']
    queryset = ExternalCompany.objects.select_related('user').prefetch_related('extra_emails')

    def _payload(self, company):
        return ExternalCompanySerializer(self.get_queryset().get(pk=company.pk)).data

    def create(self, request, *args, **kwargs):
        serializer = ExternalCompanyWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            user = User.objects.create_user(
                username=data['username'], password=_random_password(),
                first_name=data['name'], last_name='', email=data['email'],
                main_page='DOC', is_active=False, is_in_change_password=True,
            )
            set_user_doc_groups(user, {ROLE_EXTERNAL})
            company = ExternalCompany.objects.create(name=data['name'], user=user)
            ExternalCompanyEmail.objects.bulk_create(
                ExternalCompanyEmail(company=company, email=email) for email in data['extra_emails'])
        return Response(self._payload(company), status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        company = self.get_object()
        current = ExternalCompanySerializer(company).data
        payload = {**current, **request.data}
        serializer = ExternalCompanyWriteSerializer(data=payload, context={'company': company})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=company.user_id)
            user.first_name, user.last_name = data['name'], ''
            user.username, user.email = data['username'], data['email']
            company.name = data['name']
            if 'is_active' in request.data and data.get('is_active') is not None \
                    and data['is_active'] != company.is_active:
                company.is_active = data['is_active']
                if company.is_active:
                    require_new_password(user)  # po włączeniu firma ustawia nowe hasło
                else:
                    lock_account(user)
            user.save()
            company.save()
            company.extra_emails.all().delete()
            ExternalCompanyEmail.objects.bulk_create(
                ExternalCompanyEmail(company=company, email=email) for email in data['extra_emails'])
        return Response(self._payload(company))

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        """Firma ustawi nowe hasło przez „Nowy użytkownik / Zapomniałem hasła”; stare przestaje działać."""
        company = self.get_object()
        if not company.is_active:
            return Response({'detail': 'Firma jest wyłączona – najpierw ją włącz.'},
                            status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=company.user_id)
            require_new_password(user)
            user.save()
        return Response(self._payload(company))


# --- Maile ------------------------------------------------------------------------

def company_of(user):
    """Aktywna firma, do której należy konto (None – to nie jest konto aktywnej firmy)."""
    company = getattr(user, 'external_company', None) if user else None
    try:
        return company if company and company.is_active else None
    except ExternalCompany.DoesNotExist:
        return None


def mail_approval_waiting(users) -> None:
    """Suchy mail do firmy: coś czeka na akceptację – bez numeru, tytułu, opisu i linku."""
    emails = []
    for user in users:
        if company_of(user):
            emails.append(user.email)
    send_mail_async(emails, 'Instrukcja do akceptacji', '\n'.join([
        'Czeka na Was instrukcja do akceptacji.',
        'Zaloguj się do aplikacji na komputerze w sieci Bitron.',
        '',
        NO_REPLY,
    ]))


def notify_external_company(version) -> None:
    """
    Zatwierdzona wersja ze ścieżką przez firmę: email główny i dodatkowe adresy tej firmy dostają suchą
    informację – „nowa instrukcja” albo „nowa wersja instrukcji”, bez żadnych danych instrukcji.
    """
    step = (version.approval_steps.filter(section=EXTERNAL_SECTION, status=ApprovalStep.Status.APPROVED)
            .select_related('decided_by', 'assigned_to').first())
    if not step:
        return
    company = company_of(step.assigned_to) or company_of(step.decided_by)
    if not company:
        return
    first = not (DocumentVersion.objects.filter(document_id=version.document_id, status=DocumentVersion.Status.APPROVED)
                 .exclude(pk=version.pk).exists())
    what = 'nowa instrukcja' if first else 'nowa wersja instrukcji'
    recipients = [company.user.email] + list(company.extra_emails.values_list('email', flat=True))
    send_mail_async(recipients, what[0].upper() + what[1:], '\n'.join([
        f"Została wprowadzona {what}.",
        '',
        NO_REPLY,
    ]))
