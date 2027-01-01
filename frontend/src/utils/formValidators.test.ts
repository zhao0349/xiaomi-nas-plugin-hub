import test from 'node:test';
import assert from 'node:assert/strict';
import {
  normalizeComposeStackName,
  resolveComposeStackName,
  validateComposeStackName,
  validateComposeYaml,
  validateDockerImageRef,
  validateDownloadUri,
  validateHttpUrl,
  validateHttpsUrl,
  validateRtspUrl,
} from './formValidators';

const VALID_SHA256 = `sha256:${'a1b2c3d4'.repeat(8)}`;

test('validateDockerImageRef accepts lowercase repositories with standard or mixed-case tags', () => {
  const validRefs = [
    'nginx',
    'nginx:latest',
    'alpine:3.19',
    'alpine:ReleaseCandidate',
    'mcr.microsoft.com/dotnet/sdk:8.0-Alpine',
    'library/redis:7-alpine',
    'lscr.io/linuxserver/transmission:latest',
    'ghcr.io/owner/repo/sub-app:v1.2.3',
    'ghcr.io/owner/app:Release_1.0-RC1',
    'localhost:5000/my_app:dev',
    '192.168.1.10:5000/team/service:1.0.0',
    `nginx@${VALID_SHA256}`,
    `ghcr.io/owner/app:ReleaseCandidate@${VALID_SHA256}`,
  ];
  for (const ref of validRefs) {
    assert.deepEqual(validateDockerImageRef(ref), { valid: true }, `expected valid: ${ref}`);
  }
});

test('validateDockerImageRef rejects uppercase repositories, invalid tags, whitespace, and malformed syntax', () => {
  const invalidRefs = [
    '',
    '   ',
    'INVALID UPPERCASE :::!!!',
    'Nginx:latest',
    'ghcr.io/Owner/app:latest',
    'GHCR.IO/owner/app:latest',
    'nginx:latest extra',
    'nginx:',
    'alpine:-badtag',
    'alpine:.badtag',
    'alpine:bad!tag',
    ':latest',
    'foo//bar',
    '/nginx',
    'nginx/',
    'localhost:99999/app:latest',
    'nginx@md5:0123456789abcdef',
    'nginx@sha256:short',
    `nginx@${VALID_SHA256}@${VALID_SHA256}`,
  ];
  for (const ref of invalidRefs) {
    const res = validateDockerImageRef(ref);
    assert.equal(res.valid, false, `expected invalid: ${ref}`);
    if (!res.valid) {
      assert.ok(res.message.length > 0);
    }
  }
});

test('validateComposeStackName enforces 2-64 char lowercase stack names aligned with backend contract', () => {
  assert.deepEqual(validateComposeStackName('ab'), { valid: true });
  assert.deepEqual(validateComposeStackName('media-stack'), { valid: true });
  assert.deepEqual(validateComposeStackName('stack_01-prod'), { valid: true });
  assert.deepEqual(validateComposeStackName('a'.repeat(64)), { valid: true });

  const invalidNames = [
    '',
    '   ',
    'a',
    '1',
    'BAD STACK!!!',
    'MediaStack',
    '-leading-hyphen',
    '_leading_underscore',
    'bad.dot',
    'has space',
    'a'.repeat(65),
  ];
  for (const name of invalidNames) {
    const res = validateComposeStackName(name);
    assert.equal(res.valid, false, `expected invalid: ${name}`);
  }
});

test('normalizeComposeStackName and resolveComposeStackName preserve lowercase normalization before validation', () => {
  const normalizedManual = resolveComposeStackName('  Media-Stack_01  ', 'services:\n  web:\n    image: alpine');
  assert.equal(normalizedManual, 'media-stack_01');
  assert.deepEqual(validateComposeStackName(normalizedManual), { valid: true });

  const normalizedOverride = normalizeComposeStackName('  DemoStack  ');
  assert.equal(normalizedOverride, 'demostack');
  assert.deepEqual(validateComposeStackName(normalizedOverride), { valid: true });

  const fromYamlName = resolveComposeStackName('', 'name: MyYamlStack\nservices:\n  web:\n    image: alpine');
  assert.equal(fromYamlName, 'myyamlstack');
  assert.deepEqual(validateComposeStackName(fromYamlName), { valid: true });

  const fromIndentedYamlName = resolveComposeStackName(
    '',
    '# comment at col 0\n  name: IndentedStack\n  services:\n    demo:\n      image: alpine',
  );
  assert.equal(fromIndentedYamlName, 'indentedstack');
  assert.deepEqual(validateComposeStackName(fromIndentedYamlName), { valid: true });

  const nestedOnlyYamlName = resolveComposeStackName(
    '',
    'services:\n  demo:\n    name: nested-not-top-level\n    image: alpine',
  );
  assert.equal(nestedOnlyYamlName, '');

  const fromJsonName = resolveComposeStackName(
    '',
    '{"name":"MyJsonStack","services":{"demo":{"image":"alpine"}}}',
  );
  assert.equal(fromJsonName, 'myjsonstack');
  assert.deepEqual(validateComposeStackName(fromJsonName), { valid: true });

  const invalidManual = resolveComposeStackName('BAD STACK!!!', 'services:\n  web:\n    image: alpine');
  assert.equal(validateComposeStackName(invalidManual).valid, false);
});

test('validateComposeYaml accepts valid Compose JSON and YAML including non-trivial scalars', () => {
  const validPayloads = [
    '{"services":{"demo":{"image":"alpine"}}}',
    '{"name":"demo-stack","services":{"demo":{"image":"alpine:ReleaseCandidate"}}}',
    [
      'name: media-stack',
      "# comment with apostrophe: don't break",
      'services:',
      '  web:',
      '    image: "nginx:latest"',
      "    ports: ['8080:80']",
      '    labels: { env: "prod" }',
    ].join('\n'),
    'services: { web: { image: nginx } }',
    '"services":\n  web:\n    image: alpine',
    [
      '  services:',
      '    demo:',
      '      image: alpine',
    ].join('\n'),
    [
      '# comment at col 0',
      '  name: indented-stack',
      '  services:',
      '    demo:',
      '      image: alpine',
    ].join('\n'),
    [
      'services:',
      '  web:',
      '    image: alpine',
      '    environment:',
      "      MSG: It's a [plain scalar",
    ].join('\n'),
  ];
  for (const payload of validPayloads) {
    assert.deepEqual(validateComposeYaml(payload), { valid: true }, `expected valid Compose: ${payload}`);
  }
});

test('validateComposeYaml rejects empty, invalid JSON, missing services, and non-mapping services', () => {
  const invalidPayloads = [
    '',
    '   \n  ',
    'services:\n  web:\n    image: alpine\0',
    ':::not: [valid yaml',
    '{"services": {',
    '{"version":"3.9"}',
    '{"services":{}}',
    '{"services":["demo"]}',
    '{"services":"not-an-object"}',
    'version: "3.9"\nnetworks:\n  default: {}',
    'x-config:\n  services:\n    demo:\n      image: alpine',
    '  x-config:\n    services:\n      demo:\n        image: alpine',
    'services: not-a-mapping',
  ];
  for (const payload of invalidPayloads) {
    const res = validateComposeYaml(payload);
    assert.equal(res.valid, false, `expected invalid Compose: ${payload}`);
  }
});

test('validateRtspUrl requires rtsp or rtsps protocol with non-empty host', () => {
  assert.deepEqual(validateRtspUrl('rtsp://192.168.31.120:554/Streaming/Channels/101'), { valid: true });
  assert.deepEqual(validateRtspUrl('rtsps://cam.local/live'), { valid: true });

  const invalidUrls = [
    '',
    'not-a-url',
    'http://not-rtsp-url',
    'https://192.168.31.120/stream',
    'rtsp:///no-host',
    'rtsp://192.168.31.120/has space',
  ];
  for (const url of invalidUrls) {
    const res = validateRtspUrl(url);
    assert.equal(res.valid, false, `expected invalid RTSP URL: ${url}`);
  }
});

test('validateHttpUrl requires http or https protocol with non-empty host', () => {
  assert.deepEqual(validateHttpUrl('http://192.168.1.2:5244/dav'), { valid: true });
  assert.deepEqual(validateHttpUrl('https://dav.example.com/webdav'), { valid: true });

  const invalidUrls = [
    '',
    'not-a-url',
    'ftp://dav.example.com/files',
    'rtsp://192.168.1.2/dav',
    'http:///missing-host',
    'https://dav.example.com/has space',
  ];
  for (const url of invalidUrls) {
    const res = validateHttpUrl(url);
    assert.equal(res.valid, false, `expected invalid HTTP URL: ${url}`);
  }
});

test('validateHttpsUrl requires https protocol with non-empty host', () => {
  assert.deepEqual(validateHttpsUrl('https://192.168.31.10:9303'), { valid: true });
  assert.deepEqual(validateHttpsUrl('https://nas.local:9303/api'), { valid: true });

  const invalidUrls = [
    '',
    'http://192.168.1.2:9303',
    'not-a-url',
    'https:///missing-host',
    'https://192.168.1.2:9303/has space',
  ];
  for (const url of invalidUrls) {
    const res = validateHttpsUrl(url);
    assert.equal(res.valid, false, `expected invalid HTTPS URL: ${url}`);
  }
});

test('validateDownloadUri accepts magnet:? with xt= and valid http/https URLs', () => {
  const validUris = [
    'magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567',
    'magnet:?dn=Ubuntu&xt=urn:btih:0123456789abcdef0123456789abcdef01234567',
    'http://example.org/file.iso',
    'https://example.org/image.torrent',
  ];
  for (const uri of validUris) {
    assert.deepEqual(validateDownloadUri(uri), { valid: true }, `expected valid URI: ${uri}`);
  }

  const invalidUris = [
    '',
    'invalid-not-a-url-or-magnet',
    'magnet:?dn=missing-xt',
    'magnet:?xt=',
    'ftp://example.org/file.iso',
    'http:///missing-host',
    'https://example.org/has space.iso',
  ];
  for (const uri of invalidUris) {
    const res = validateDownloadUri(uri);
    assert.equal(res.valid, false, `expected invalid URI: ${uri}`);
  }
});
