"""Manifest-only publication, scoped auth, retry and credential boundaries."""
import io
import json
import pathlib
import sys
import time
import unittest
import urllib.error
from email.message import Message
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
from registry_http import NoRedirect, RegistryHTTP, RegistryHTTPError
from mirror_acr import ManifestRejected, Registry, content_tag, manifest_digest

SECRETS = {'ACR_REGISTRY': 'instance.cn-chengdu.personal.cr.aliyuncs.com', 'ACR_NAMESPACE': 'private',
           'ACR_USERNAME': 'a-user', 'ACR_PASSWORD': 'a-password'}
REF = SECRETS['ACR_REGISTRY'] + '/private/mirror:sha256-' + 'a' * 64


def response(body=b'', headers=None):
    result = Mock()
    result.read.return_value = body
    result.headers = headers or {}
    result.__enter__ = Mock(return_value=result)
    result.__exit__ = Mock(return_value=False)
    return result


def error(status, body=None, realm='https://dockerauth-cn-chengdu.aliyuncs.com/auth'):
    headers = Message()
    headers['WWW-Authenticate'] = f'Bearer realm="{realm}",service="acr-service"'
    return urllib.error.HTTPError('https://registry.invalid', status, 'error', headers,
                                  io.BytesIO(json.dumps(body or {}).encode()))


def authenticated(read_only=False):
    client = RegistryHTTP(SECRETS, read_only=read_only)
    client.token, client.expires = 'cached-token', time.monotonic() + 1000
    client.opener = Mock()
    return client


class ManifestHTTPTests(unittest.TestCase):
    def test_auth_is_scoped_and_cached_for_multiple_manifest_reads(self):
        client = RegistryHTTP(SECRETS)
        client.opener = Mock()
        client.opener.open.side_effect = [error(401), response(b'{"token":"bearer","expires_in":3600}'),
                                          response(b'first'), response(b'second')]
        self.assertEqual(client.inspect(REF), b'first')
        self.assertEqual(client.inspect(REF), b'second')
        requests = [call.args[0] for call in client.opener.open.call_args_list]
        self.assertNotIn('Authorization', requests[0].headers)
        self.assertTrue(requests[1].get_header('Authorization').startswith('Basic '))
        self.assertIn('scope=repository%3Aprivate%2Fmirror%3Apull%2Cpush', requests[1].full_url)
        self.assertTrue(all(r.get_header('Authorization') == 'Bearer bearer' for r in requests[2:]))
        self.assertTrue(all('a-password' not in r.full_url for r in requests))

    def test_token_exchange_refuses_foreign_insecure_or_redirected_endpoints(self):
        for realm in ('https://phishing.example/auth', 'http://dockerauth-cn-chengdu.aliyuncs.com/auth',
                      'https://dockerauth-cn-beijing.aliyuncs.com/auth',
                      'https://user@dockerauth-cn-chengdu.aliyuncs.com/auth'):
            client = RegistryHTTP(SECRETS)
            client.opener = Mock()
            client.opener.open.side_effect = error(401, realm=realm)
            with self.assertRaisesRegex(RuntimeError, 'untrusted'):
                client.inspect(REF)
            self.assertEqual(client.opener.open.call_count, 1)
        with self.assertRaisesRegex(RuntimeError, 'redirect'):
            NoRedirect().redirect_request(None, None, 302, '', {}, 'https://elsewhere.example')

    def test_only_registry_manifest_not_found_is_missing(self):
        for code in ('MANIFEST_UNKNOWN', 'NAME_UNKNOWN'):
            client = authenticated()
            client.opener.open.side_effect = error(404, {'errors': [{'code': code}]})
            self.assertIsNone(client.inspect(REF))
        for status, code in ((403, 'DENIED'), (404, 'OTHER_ERROR')):
            client = authenticated()
            client.opener.open.side_effect = error(status, {'errors': [{'code': code}]})
            with self.assertRaises(RegistryHTTPError): client.inspect(REF)

    def test_manifest_only_tag_preserves_bytes_and_never_calls_blob_endpoints(self):
        client = authenticated()
        raw = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","layers":[]}'
        ref = REF.rsplit(':', 1)[0] + ':' + content_tag(manifest_digest(raw))
        client.opener.open.side_effect = [response(), response(raw)]
        client.tag(raw, ref)
        self.assertEqual(client.inspect(ref), raw)
        requests = [c.args[0] for c in client.opener.open.call_args_list]
        self.assertEqual([r.get_method() for r in requests], ['PUT', 'GET'])
        self.assertEqual(requests[0].data, raw)
        self.assertTrue(all('/manifests/' in r.full_url and '/blobs/' not in r.full_url for r in requests))

    def test_expired_bearer_is_refreshed_once_without_treating_401_as_missing(self):
        client = authenticated()
        client.opener.open.side_effect = [error(401), error(401), response(b'{"token":"renewed","expires_in":600}'), response(b'raw')]
        self.assertEqual(client.inspect(REF), b'raw')
        self.assertEqual(client.opener.open.call_args.args[0].get_header('Authorization'), 'Bearer renewed')

    def test_retries_are_bounded_and_preserve_raw_manifest_body(self):
        client = authenticated()
        client.opener.open.side_effect = [error(503) for _ in range(4)]
        with patch('registry_http.time.sleep') as sleep, self.assertRaises(RegistryHTTPError):
            client.inspect(REF)
        self.assertEqual(client.opener.open.call_count, 4)
        self.assertEqual(sleep.call_count, 3)

    def test_read_only_and_repository_boundaries_reject_writes_before_auth(self):
        client = authenticated(read_only=True)
        with self.assertRaises(ValueError): client.tag(b'{}', REF)
        self.assertNotIn('push', client.scope)
        for ref in (REF.replace('/mirror:', '/other:'), REF.replace('sha256-', 'latest-'), 'https://' + REF):
            with self.assertRaises(ValueError): client.inspect(ref)
        client.opener.open.assert_not_called()

    def test_manifest_rejections_and_auth_failures_remain_distinct(self):
        registry = Registry(pathlib.Path('/tmp/test-auth.json'), SECRETS)
        registry.metadata = Mock()
        registry.metadata.tag.side_effect = RegistryHTTPError(403, b'{"errors":[{"code":"DENIED","message":"unknown manifest class for application/vnd.oci.empty.v1+json"}]}')
        with self.assertRaises(ManifestRejected): registry.tag_manifest(b'{}', REF)
        registry.metadata.tag.side_effect = RegistryHTTPError(403, b'{"errors":[{"code":"DENIED","message":"access denied"}]}')
        with self.assertRaises(RuntimeError) as caught: registry.tag_manifest(b'{}', REF)
        self.assertNotIsInstance(caught.exception, ManifestRejected)
