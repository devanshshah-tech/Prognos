from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.core.files.base import ContentFile
from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, override_settings
from django.core.exceptions import SuspiciousFileOperation

from .drive_storage import PrivateDriveStorage, DriveStorageError


@override_settings(MAX_IMAGE_BYTES=1024)
class DriveStorageTests(SimpleTestCase):
    def setUp(self):
        self.storage = PrivateDriveStorage('synthetic-not-a-credential.json', 'synthetic_root')

    def test_uuid_folder_path_becomes_opaque_file_reference_without_truncation(self):
        path = 'patient_' + 'a' * 32 + '/visit_' + 'b' * 32 + '/' + 'c' * 32 + '.jpg'
        with patch('users.drive_storage.authorized_session') as session, \
                patch.object(self.storage, '_folder', side_effect=['patient_folder', 'visit_folder']) as folder, \
                patch.object(self.storage, '_create', return_value='synthetic_file') as create:
            self.assertEqual(self.storage.save(path, ContentFile(b'jpeg'), max_length=100), 'drive/synthetic_file')
            self.assertEqual(folder.call_count, 2)
            self.assertEqual(create.call_args.args[1]['parents'], ['visit_folder'])
            self.assertEqual(create.call_args.args[2], b'jpeg')

    def test_invalid_paths_and_large_writes_are_rejected_before_network(self):
        with patch('users.drive_storage.authorized_session') as session:
            for name in ('../../private', 'photos/legacy.jpg', 'drive/file'):
                with self.assertRaises((DriveStorageError, SuspiciousFileOperation)):
                    self.storage.save(name, ContentFile(b'jpeg'))
            path = 'patient_' + 'a' * 32 + '/visit_' + 'b' * 32 + '/' + 'c' * 32 + '.jpg'
            with self.assertRaises(DriveStorageError):
                self.storage.save(path, ContentFile(b'x' * 1025))
            session.assert_not_called()

    def test_bounded_private_download_and_no_public_url(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.iter_content.return_value = [b'jpeg']
        with patch('users.drive_storage.authorized_session'), \
                patch.object(self.storage, '_metadata', return_value={'size': '4'}), \
                patch.object(self.storage, '_request', return_value=response):
            with self.storage.open('drive/synthetic_file') as result:
                self.assertEqual(result.read(), b'jpeg')
            response.iter_content.return_value = [b'x' * 1025]
            with self.assertRaises(DriveStorageError):
                self.storage.open('drive/synthetic_file')
        with self.assertRaises(ValueError):
            self.storage.url('drive/synthetic_file')

    def test_ambiguous_failed_upload_attempts_cleanup_of_preallocated_id(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.json.return_value = {'ids': ['preallocated']}
        session = MagicMock()
        session.delete.return_value.__enter__.return_value.status_code = 204
        with patch.object(self.storage, '_request', side_effect=[response, DriveStorageError('synthetic')]):
            with self.assertRaises(DriveStorageError):
                self.storage._create(session, {'name': 'synthetic.jpg'}, b'jpeg')
        self.assertTrue(session.delete.call_args.args[0].endswith('/preallocated'))

    def test_unmarked_or_legacy_references_cannot_be_deleted(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.json.return_value = {'mimeType': 'image/jpeg', 'size': '4'}
        with patch('users.drive_storage.authorized_session') as session, \
                patch.object(self.storage, '_request', return_value=response):
            with self.assertRaises(DriveStorageError):
                self.storage.delete('drive/unmarked')
            with self.assertRaises(DriveStorageError):
                self.storage._reference('photos/legacy.jpg')


@override_settings(DRIVE_STORAGE_OWNER_EMAIL='synthetic-owner@example.test',
                   DRIVE_LOCATION_FOLDER_IDS={'AnandHospital': 'synthetic-location'})
class OriginalDriveReconnectTests(SimpleTestCase):
    def test_reconnect_verifies_original_root_and_keeps_prior_token_on_failure(self):
        with TemporaryDirectory() as path, override_settings(BASE_DIR=Path(path)), patch.dict(os.environ, {
            'DRIVE_ROOT_FOLDER_ID': 'synthetic-root',
        }):
            directory = Path(path) / '.secrets'
            directory.mkdir()
            (directory / 'drive-client.json').write_text(json.dumps({'installed': {
                'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
                'token_uri': 'https://oauth2.googleapis.com/token',
            }}))
            token = directory / 'drive-token.json'
            token.write_text('synthetic-prior')
            command = 'users.management.commands.connect_drive'
            with patch(command + '.InstalledAppFlow.from_client_config') as flow, \
                    patch(command + '.AuthorizedSession') as authorized, \
                    patch(command + '.PrivateDriveStorage._request') as request, \
                    patch(command + '.PrivateDriveStorage._create') as create:
                credentials = flow.return_value.run_local_server.return_value
                credentials.refresh_token = 'synthetic-refresh'
                credentials.to_json.return_value = 'synthetic-replacement'
                identity = authorized.return_value.__enter__.return_value.get.return_value
                identity.json.return_value = {'email': 'synthetic-owner@example.test', 'email_verified': True}
                with self.assertRaises(CommandError):
                    call_command('connect_drive', expected_email='wrong@example.test', reconnect=True)
                flow.assert_not_called()
                root = MagicMock()
                root.__enter__.return_value = root
                root.json.return_value = {'ownedByMe': True, 'shared': True,
                                          'mimeType': 'application/vnd.google-apps.folder'}
                request.return_value = root
                with self.assertRaises(CommandError):
                    call_command('connect_drive', expected_email='synthetic-owner@example.test', reconnect=True)
                self.assertEqual(token.read_text(), 'synthetic-prior')
                create.assert_not_called()

                root.json.return_value['shared'] = False
                location = MagicMock()
                location.__enter__.return_value = location
                location.json.return_value = {**root.json.return_value, 'parents': ['synthetic-root']}
                created = MagicMock()
                created.__enter__.return_value = created
                cleanup = MagicMock()
                cleanup.__enter__.return_value = cleanup

                def create_sample(session, metadata, sample):
                    self.assertEqual(metadata['parents'], ['synthetic-root'])
                    created.content = sample
                    return 'synthetic-verification'

                create.side_effect = create_sample
                request.side_effect = [root, location, created, cleanup]
                call_command('connect_drive', expected_email='synthetic-owner@example.test',
                             reconnect=True, stdout=StringIO())
                self.assertEqual(token.read_text(), 'synthetic-replacement')
                self.assertIn('synthetic-root', (Path(path) / '.env.local').read_text())
                self.assertEqual(create.call_count, 1)
                self.assertEqual(request.call_args_list[-1].args[1], 'DELETE')


@override_settings(DRIVE_ROOT_FOLDER_ID='synthetic-root',
                   DRIVE_LOCATION_FOLDER_IDS={'AnandHospital':'synthetic-location'})
class BrowserOriginalDriveVerificationTests(SimpleTestCase):
    def test_original_verification_checks_folders_and_known_reference_before_synthetic_write(self):
        from types import SimpleNamespace
        from .workspace_drive import verify_original_drive
        connection = SimpleNamespace(root_id='')
        root = MagicMock()
        root.__enter__.return_value = root
        root.json.return_value = {'ownedByMe': True, 'shared': False,
                                  'mimeType': 'application/vnd.google-apps.folder'}
        location = MagicMock()
        location.__enter__.return_value = location
        location.json.return_value = {**root.json.return_value, 'parents':['synthetic-root']}
        read = MagicMock()
        read.__enter__.return_value = read
        read.content = b'synthetic-jpeg'
        cleanup = MagicMock()
        cleanup.__enter__.return_value = cleanup
        with patch('users.workspace_drive.drive_session'), \
                patch.object(PrivateDriveStorage, '_request', side_effect=[root, location, read, cleanup]) as request, \
                patch.object(PrivateDriveStorage, '_metadata') as metadata, \
                patch.object(PrivateDriveStorage, '_create', return_value='synthetic-verification') as create:
            verify_original_drive(connection, object(), ['drive/synthetic-known'], b'synthetic-jpeg')
            self.assertEqual(connection.root_id, 'synthetic-root')
            self.assertEqual(metadata.call_args.args[1], 'drive/synthetic-known')
            self.assertEqual(create.call_args.args[1]['parents'], ['synthetic-root'])
            self.assertEqual(request.call_args_list[-1].args[1], 'DELETE')
        root.json.return_value['shared'] = True
        with patch('users.workspace_drive.drive_session'), \
                patch.object(PrivateDriveStorage, '_request', return_value=root), \
                patch.object(PrivateDriveStorage, '_create') as create:
            with self.assertRaises(DriveStorageError):
                verify_original_drive(connection, object(), [], b'synthetic-jpeg')
            create.assert_not_called()
