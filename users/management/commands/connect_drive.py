"""One-time operator OAuth setup; never part of assistant/doctor sign-in."""
import json
import os
from io import BytesIO
from uuid import uuid4
from tempfile import NamedTemporaryFile

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from dotenv import set_key
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import AuthorizedSession
from PIL import Image

from users.drive_storage import API, PrivateDriveStorage, SCOPES


class Command(BaseCommand):
    help = 'Authorize a clinic-owned My Drive and create a private app folder. Does not enable Drive storage.'

    def add_arguments(self, parser):
        parser.add_argument('--expected-email', required=True)
        parser.add_argument('--reconnect', action='store_true', help='Reauthorize the existing private Drive root.')

    def handle(self, *args, **options):
        directory = settings.BASE_DIR / '.secrets'
        client_file = directory / 'drive-client.json'
        token_file = directory / 'drive-token.json'
        reconnect = options['reconnect']
        expected_email = options['expected_email'].strip().lower()
        existing_root = os.getenv('DRIVE_ROOT_FOLDER_ID', '')
        if reconnect:
            if not existing_root:
                raise CommandError('The existing Drive root must be configured before reconnection.')
            if settings.DRIVE_STORAGE_OWNER_EMAIL and expected_email != settings.DRIVE_STORAGE_OWNER_EMAIL.lower():
                raise CommandError('Use the original verified storage owner.')
        elif token_file.exists() or existing_root:
            raise CommandError('Existing Drive storage is configured; use --reconnect to preserve the root.')
        if not client_file.exists():
            raise CommandError('Save the separate Desktop OAuth client JSON as .secrets/drive-client.json first.')
        config = json.loads(client_file.read_text(encoding='utf-8-sig'))
        client = config.get('installed', {})
        if client.get('auth_uri') != 'https://accounts.google.com/o/oauth2/auth' or client.get('token_uri') != 'https://oauth2.googleapis.com/token':
            raise CommandError('Expected a Google Desktop OAuth client JSON.')
        try:
            flow = InstalledAppFlow.from_client_config(config, SCOPES, autogenerate_code_verifier=True)
            credentials = flow.run_local_server(host='127.0.0.1', port=0, timeout_seconds=300,
                prompt='consent select_account', access_type='offline',
                authorization_prompt_message='Finish storage authorization in the browser window.',
                success_message='Authorization received. You may close this tab and return to the terminal.')
            if not credentials.refresh_token:
                raise CommandError('No offline refresh token received; reconnect with consent.')
            with AuthorizedSession(credentials) as session:
                response = session.get('https://openidconnect.googleapis.com/v1/userinfo', timeout=30)
                response.raise_for_status()
                identity = response.json()
                if not identity.get('email_verified') or identity.get('email', '').lower() != expected_email:
                    raise CommandError('Selected Google account does not match the expected verified storage owner.')
                storage = PrivateDriveStorage(str(token_file), existing_root if reconnect else 'temporary')
                if reconnect:
                    root = storage.root_folder_id
                    with storage._request(session, 'GET', API + '/' + root,
                            params={'fields': 'ownedByMe,shared,trashed,mimeType'}) as root_response:
                        metadata = root_response.json()
                    if (metadata.get('ownedByMe') is not True or metadata.get('shared') is not False
                            or metadata.get('trashed') or metadata.get('mimeType') != 'application/vnd.google-apps.folder'):
                        raise CommandError('The original private Drive root could not be verified.')
                    for folder in settings.DRIVE_LOCATION_FOLDER_IDS.values():
                        if not folder:
                            continue
                        with storage._request(session, 'GET', API + '/' + storage._id(folder),
                                params={'fields': 'ownedByMe,shared,trashed,mimeType,parents'}) as folder_response:
                            metadata = folder_response.json()
                        if (metadata.get('ownedByMe') is not True or metadata.get('shared') is not False
                                or metadata.get('trashed') or metadata.get('mimeType') != 'application/vnd.google-apps.folder'
                                or root not in metadata.get('parents', [])):
                            raise CommandError('An existing private Drive location could not be verified.')
                    with BytesIO() as buffer:
                        Image.new('RGB', (8, 8), '#eee').save(buffer, format='JPEG')
                        sample = buffer.getvalue()
                    test_id = storage._create(session, {
                        'name': f'reconnect-verification-{uuid4().hex}.jpg', 'parents': [root],
                        'mimeType': 'image/jpeg',
                    }, sample)
                    try:
                        with storage._request(session, 'GET', API + '/' + test_id,
                                params={'alt': 'media'}) as response:
                            if response.content != sample:
                                raise CommandError('Drive reconnection verification failed.')
                    finally:
                        with storage._request(session, 'DELETE', API + '/' + test_id):
                            pass
                else:
                    root = storage._create(session, {'name': 'Clinical Records',
                        'mimeType': 'application/vnd.google-apps.folder'})
            directory.mkdir(mode=0o700, exist_ok=True)
            if reconnect:
                # Replace the credential only after verifying the original owner and folders.
                temporary = None
                try:
                    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, delete=False) as output:
                        temporary = output.name
                        output.write(credentials.to_json())
                    os.replace(temporary, token_file)
                finally:
                    if temporary and os.path.exists(temporary):
                        os.unlink(temporary)
            else:
                descriptor = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                    output.write(credentials.to_json())
            env_file = settings.BASE_DIR / '.env.local'
            set_key(str(env_file), 'DRIVE_CREDENTIALS_FILE', str(token_file))
            set_key(str(env_file), 'DRIVE_ROOT_FOLDER_ID', root)
            set_key(str(env_file), 'DRIVE_STORAGE_OWNER_EMAIL', expected_email)
        except CommandError:
            raise
        except Exception:
            raise CommandError('Drive authorization/setup failed. No credentials were printed; check API access and OAuth configuration.') from None
        self.stdout.write(self.style.SUCCESS(
            'Storage owner verified; existing root retained.' if reconnect else 'Storage owner verified; private app folder created.'))
        self.stdout.write('Credentials saved in ignored .secrets. PHOTO_STORAGE was not changed. Run verify_drive next.')
