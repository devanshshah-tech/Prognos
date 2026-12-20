"""Private Drive credentials, versioned reconnection, and scoped photo storage."""

import json
import re
import uuid
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.urls import reverse
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

from .drive_storage import API, SCOPES, DriveStorageError, PrivateDriveStorage, drive_session
from .models import HospitalDriveConnection
from .case_numbers import ANAND


GOOGLE_TOKEN_URI = 'https://oauth2.googleapis.com/token'
DRIVE_ACTIVATION_SCOPE = SCOPES[0]


def configured():
    try:
        callback = urlsplit(settings.HOSPITAL_DRIVE_REDIRECT_URI)
        local_pilot = (settings.DEBUG and settings.HOSPITAL_DRIVE_ALLOW_LOCAL_HTTP
                       and callback.scheme == 'http' and callback.hostname in ('localhost', '127.0.0.1'))
        if not (settings.HOSPITAL_DRIVE_CLIENT_ID and settings.HOSPITAL_DRIVE_CLIENT_SECRET
                and (callback.scheme == 'https' or local_pilot) and callback.hostname and not callback.username
                and not callback.password and not callback.query and not callback.fragment
                and callback.path == reverse('hospital_drive_callback')):
            return False
        credential_cipher()
    except (ValueError, DriveStorageError):
        return False
    return True


def credential_cipher():
    if not settings.HOSPITAL_DRIVE_KEYS:
        raise DriveStorageError('Storage encryption is unavailable.', diagnostic_code='credentials_unavailable')
    return MultiFernet([Fernet(key) for key in settings.HOSPITAL_DRIVE_KEYS])


def oauth_flow(*, state, verifier, redirect_uri=None):
    config = {'web': {
        'client_id': settings.HOSPITAL_DRIVE_CLIENT_ID, 'client_secret': settings.HOSPITAL_DRIVE_CLIENT_SECRET,
        'auth_uri': 'https://accounts.google.com/o/oauth2/auth', 'token_uri': GOOGLE_TOKEN_URI,
    }}
    return Flow.from_client_config(config, scopes=SCOPES, state=state, code_verifier=verifier,
        redirect_uri=redirect_uri or settings.HOSPITAL_DRIVE_REDIRECT_URI)


def encrypt_credentials(connection, credentials):
    identity = {'hospital': str(connection.hospital_id), 'connection': str(connection.pk)}
    fields = json.loads(credentials.to_json())
    oauth = {key: fields[key] for key in ('token', 'refresh_token', 'expiry', 'scopes') if key in fields}
    return credential_cipher().encrypt(json.dumps({**identity, 'oauth': oauth}).encode())


def credentials_for(connection):
    try:
        raw = json.loads(credential_cipher().decrypt(bytes(connection.credential)))
        if raw['hospital'] != str(connection.hospital_id) or raw['connection'] != str(connection.pk):
            raise ValueError
        credentials = HospitalCredentials.from_authorized_user_info({
            **raw['oauth'], 'client_id': settings.HOSPITAL_DRIVE_CLIENT_ID,
            'client_secret': settings.HOSPITAL_DRIVE_CLIENT_SECRET,
        }, scopes=SCOPES)
    except (InvalidToken, ValueError, TypeError, KeyError) as error:
        raise DriveStorageError('Storage credentials are unavailable.', diagnostic_code='credentials_unavailable') from error
    credentials.connection = connection
    return credentials


class HospitalCredentials(Credentials):
    def refresh(self, request):
        current = HospitalDriveConnection.objects.filter(pk=self.connection.pk,
            version=self.connection.version, credential=self.connection.credential,
            state=HospitalDriveConnection.State.CONNECTED)
        try:
            super().refresh(request)
        except RefreshError as error:
            if any(isinstance(part, dict) and part.get('error') == 'invalid_grant' for part in error.args):
                raise RevokedHospitalDriveGrant(current) from None
            raise
        next_credential = encrypt_credentials(self.connection, self)
        if current.update(credential=next_credential):
            self.connection.credential = next_credential


class RevokedHospitalDriveGrant(DriveStorageError):
    def __init__(self, current):
        super().__init__('The hospital needs to reconnect Google Drive.', diagnostic_code='auth_refresh_failed')
        self.current = current

    def mark_reconnect_required(self):
        self.current.update(state=HospitalDriveConnection.State.RECONNECT)


class OriginalDriveStorage(PrivateDriveStorage):
    def session(self):
        connection = HospitalDriveConnection.objects.filter(
            kind=HospitalDriveConnection.Kind.ORIGINAL, hospital__legacy_capture_location=ANAND).first()
        if connection is None:
            return super().session()
        if connection.state != HospitalDriveConnection.State.CONNECTED or connection.root_id != self.root_folder_id:
            raise DriveStorageError('The original hospital storage needs to reconnect.', diagnostic_code='auth_refresh_failed')
        return drive_session(credentials_for(connection))


def verify_original_drive(connection, credentials, known_photos, sample):
    # Reauthorize existing IDs through the new credential. No new root or
    # location is created, and legacy file paths and markers remain unchanged.
    storage = PrivateDriveStorage('', settings.DRIVE_ROOT_FOLDER_ID, settings.DRIVE_LOCATION_FOLDER_IDS)
    if connection.root_id and connection.root_id != storage.root_folder_id:
        raise DriveStorageError('The configured original Drive root changed.')
    connection.root_id = storage.root_folder_id
    with drive_session(credentials) as session:
        for folder_id in [storage.root_folder_id, *storage.location_folder_ids.values()]:
            with storage._request(session, 'GET', API + '/' + folder_id,
                    params={'fields': 'ownedByMe,shared,trashed,mimeType,parents'}) as response:
                metadata = response.json()
            if (metadata.get('ownedByMe') is not True or metadata.get('shared') is not False
                    or metadata.get('trashed') or metadata.get('mimeType') != 'application/vnd.google-apps.folder'
                    or (folder_id != storage.root_folder_id and storage.root_folder_id not in metadata.get('parents', []))):
                raise DriveStorageError('An original private storage folder could not be verified.')
        for name in known_photos:
            storage._metadata(session, name)
        # Verify write/read/delete using only a synthetic photograph.
        file_id = storage._create(session, {
            'name': f'verification-{uuid.uuid4().hex}.jpg', 'parents': [connection.root_id],
            'mimeType': 'image/jpeg',
        }, sample)
        try:
            with storage._request(session, 'GET', API + '/' + file_id, params={'alt': 'media'}) as response:
                if response.content != sample:
                    raise DriveStorageError('Storage verification did not match the test upload.')
        finally:
            with storage._request(session, 'DELETE', API + '/' + file_id):
                pass


class HospitalDriveStorage(PrivateDriveStorage):
    def __init__(self, connection):
        self.connection = connection
        self.root_folder_id = self._id(connection.root_id) if connection.root_id else None

    def session(self):
        connection = HospitalDriveConnection.objects.filter(pk=self.connection.pk,
            hospital_id=self.connection.hospital_id, kind=HospitalDriveConnection.Kind.WORKSPACE,
            state=HospitalDriveConnection.State.CONNECTED).first()
        if connection is None:
            raise DriveStorageError('The hospital needs to reconnect Google Drive.', diagnostic_code='auth_refresh_failed')
        return drive_session(credentials_for(connection))

    def storage_properties(self):
        return {'clinical_records': 'v1', 'storage_connection': self.connection.pk.hex}

    def _metadata(self, session, name):
        metadata = super()._metadata(session, name)
        if self.connection.root_id not in metadata.get('parents', ()):
            raise DriveStorageError('The photograph is outside its private storage folder.')
        return metadata

    def _save(self, name, content):
        if not re.fullmatch(r'[a-f0-9]{32}\.jpg', name):
            raise DriveStorageError('Invalid private photo path.')
        data = content.read(settings.MAX_IMAGE_BYTES + 1)
        if len(data) > settings.MAX_IMAGE_BYTES:
            raise DriveStorageError('Compressed photograph exceeds storage bounds.')
        if not self.root_folder_id:
            raise DriveStorageError('The hospital storage folder is unavailable.')
        with self.session() as session:
            file_id = self._create(session, {'name': name, 'parents': [self.root_folder_id],
                                           'mimeType': 'image/jpeg'}, data)
        return 'drive/' + file_id


def private_root(storage, session, hospital_id, previous_root):
    # Drive permits duplicate names. Only the app-owned workspace marker identifies a root.
    marker = hospital_id.hex
    if previous_root:
        root = previous_root
    else:
        query = (f"appProperties has {{ key='hospital_root' and value='{marker}' }} "
                 "and mimeType='application/vnd.google-apps.folder' and trashed=false")
        with storage._request(session, 'GET', API, params={
                'q': query, 'fields': 'files(id),nextPageToken', 'pageSize': 2}) as response:
            result = response.json()
        matches = result.get('files', [])
        if len(matches) > 1 or result.get('nextPageToken'):
            raise DriveStorageError('Duplicate hospital folders require review.', diagnostic_code='duplicate_folders')
        root = storage._id(matches[0]['id']) if matches else storage._create(session, {
            'name': settings.APP_NAME, 'mimeType': 'application/vnd.google-apps.folder',
            'parents': ['root'], 'appProperties': {'hospital_root': marker},
        })

    with storage._request(session, 'GET', API + '/' + storage._id(root),
            params={'fields': 'ownedByMe,shared,trashed,mimeType,appProperties'}) as response:
        metadata = response.json()
    if (metadata.get('ownedByMe') is not True or metadata.get('shared') is not False or metadata.get('trashed')
            or metadata.get('mimeType') != 'application/vnd.google-apps.folder'
            or metadata.get('appProperties', {}).get('hospital_root') != marker):
        raise DriveStorageError('The hospital storage folder could not be verified.')
    return root


def verify_drive(connection, credentials, known_photo, sample):
    storage = HospitalDriveStorage(connection)
    with drive_session(credentials) as session:
        connection.root_id = private_root(storage, session, connection.hospital_id, connection.root_id)
        if known_photo:
            storage._metadata(session, known_photo)
        file_id = storage._create(session, {
            'name': f'verification-{uuid.uuid4().hex}.jpg', 'parents': [connection.root_id],
            'mimeType': 'image/jpeg',
        }, sample)
        try:
            with storage._request(session, 'GET', API + '/' + file_id, params={'alt': 'media'}) as response:
                if response.content != sample:
                    raise DriveStorageError('Storage verification did not match the test upload.')
        finally:
            with storage._request(session, 'DELETE', API + '/' + file_id):
                pass
