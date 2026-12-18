const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function microphone(extras = {}) {
    const window = {};
    const origin = 'https://test.invalid';
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../../data/static/js/chat/browser-voice.js'), 'utf8'), {
        window, URL, btoa, location: {origin}, document: {currentScript: {src: origin + '/browser-voice.js'}},
        WebSocket: {OPEN: 1, CLOSING: 2}, ...extras,
    });
    const sent = [];
    const session = new window.AurvekBrowserVoice({});
    session.ready = true;
    session.socket = {readyState: 1, send: data => sent.push(JSON.parse(data)), close() {}};
    return {session, sent};
}

const speech = new Float32Array(2048).fill(0.25);
const silence = new Float32Array(2048);

test('continuous speech passes a minute without a reply, interruption or omitted samples', () => {
    const {session, sent} = microphone();
    for (let i = 0; i < 600; i++) session.acceptSamples(speech);
    assert.deepEqual(sent.map(message => message.event), ['utterance_part']);
    assert.equal(session.busy, false);
    for (let i = 0; i < 6; i++) session.acceptSamples(silence);
    assert.deepEqual(sent.map(message => message.event), ['utterance_part', 'utterance']);
    const sizes = sent.map(message => Buffer.from(message.audio, 'base64').readUInt32LE(40));
    assert.ok(sizes.every(size => size <= 60 * 16000 * 2));
    assert.equal(sizes[0] + sizes[1], 606 * 2048 * 2);
    assert.equal(session.busy, true);
});

test('a short pause near the transport limit keeps the next word intact', () => {
    const {session, sent} = microphone();
    for (let i = 0; i < 440; i++) session.acceptSamples(speech);
    session.acceptSamples(silence);
    session.acceptSamples(silence);
    for (let i = 0; i < 467; i++) session.acceptSamples(speech);
    const sizes = sent.map(message => Buffer.from(message.audio, 'base64').readUInt32LE(40));
    assert.deepEqual(sizes, [441 * 2048 * 2, 460 * 2048 * 2]);
    assert.equal(session.busy, false);
});

test('hanging up flushes the tail without asking the assistant to answer', async () => {
    const {session, sent} = microphone();
    for (let i = 0; i < 466; i++) session.acceptSamples(speech);
    await session.endSession();
    assert.deepEqual(sent.map(message => message.event), ['utterance_part', 'utterance_part', 'stop']);
    assert.ok(Buffer.from(sent[1].audio, 'base64').readUInt32LE(40) >= 1600 * 2);
});

test('a transcription gap is visible with its affected interval', async () => {
    const errors = [];
    const {session} = microphone({
        NotificationModal: {error: (...args) => errors.push(args)},
        AurvekI18n: {t: key => key},
    });
    await session.handleMessage({event: 'notice', message: 'voice_transcript_incomplete', interval: [58, 117]});
    assert.equal(errors.length, 1);
    assert.match(errors[0][0], /no_transcript.*00:00:58.*00:01:57/);
});
