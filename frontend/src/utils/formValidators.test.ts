import test from 'node:test';
import assert from 'node:assert/strict';
import {
  validateComposeStackName,
  validateComposeYaml,
  validateDockerImageRef,
  validateDownloadUri,
  validateHttpUrl,
  validateHttpsUrl,
  validateRtspUrl,
} from './formValidators';

const VALID_SHA256 = `sha256:${'a1b2c3d4'.repeat(8)}`;

test('validateDockerImageRef accepts standard lowercase image references', () => {
  const validRefs = [
    'nginx',
    'nginx:latest',
    'alpine:3.19',
    'library/redis:7-alpine',
    'lscr.io/linuxserver/transmission:latest',
    'ghcr.io/owner/repo/sub-app:v1.2.3',
    'localhost:5000/my_app:dev',
    '192.168.1.10:5000/team/service:1.0.0',
    `nginx@${VALID_SHA256}`,
    `ghcr.io/owner/app:1.0@${VALID_SHA256}`,
  ];
  for (const ref of validRefs) {
    assert.deepEqual(validateDockerImageRef(ref), { valid: true }, `expected valid: ${ref}`);
  }
});

test('validateDockerImageRef rejects uppercase, whitespace, and malformed syntax', () => {
  const invalidRefs = [
    '',
    '   ',
    'INVALID UPPERCASE :::!!!',
    'Nginx:latest',
    'ghcr.io/Owner/app:latest',
    'nginx:latest extra',
    'nginx:',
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

test('validateComposeStackName validates lowercase alphanumeric stack names up to 64 chars', () => {
  assert.deepEqual(validateComposeStackName('a'), { valid: true });
  assert.deepEqual(validateComposeStackName('media-stack'), { valid: true });
  assert.deepEqual(validateComposeStackName('stack_01-prod'), { valid: true });
  assert.deepEqual(validateComposeStackName('a'.repeat(64)), { valid: true });

  const invalidNames = [
    '',
    '   ',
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

test('validateComposeYaml accepts valid compose YAML with top-level services mapping', () => {
  const validYaml = [
    'name: media-stack',
    '# comment with apostrophe: don\'t break',
    'services:',
    '  web:',
    '    image: "nginx:latest"',
    "    ports: ['8080:80']",
    '    labels: { env: "prod" }',
  ].join('\n');
  assert.deepEqual(validateComposeYaml(validYaml), { valid: true });
  assert.deepEqual(validateComposeYaml('services: { web: { image: nginx } }'), { valid: true });
});

test('validateComposeYaml rejects empty, unbalanced delimiters, and missing services mapping', () => {
  const invalidYamls = [
    '',
    '   \n  ',
    ':::not: [valid yaml',
    'services:\n  web:\n    ports: ["8080:80"',
    'services:\n  web:\n    labels: { a: 1',
    'services:\n  web:\n    image: "nginx:latest',
    "services:\n  web:\n    image: 'nginx:latest",
    'version: "3.9"\nnetworks:\n  default: {}',
    '  services:\n    web:\n      image: nginx',
    'services: not-a-mapping',
  ];
  for (const yaml of invalidYamls) {
    const res = validateComposeYaml(yaml);
    assert.equal(res.valid, false, `expected invalid YAML: ${yaml}`);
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
