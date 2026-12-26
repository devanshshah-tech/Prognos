const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const confirmationPath = '/submit-patient-details/saved/11111111-1111-4111-8111-111111111111/';
const source = fs.readFileSync('static/users/camera.js', 'utf8');

function browser(uploadsEnabled = true, userAgent = '') {
  class Element {
    constructor() { this.listeners = {}; this.children = []; this.disabled = false; this.textContent = ''; this.dataset = {}; this.style = {}; this.attributes = {}; }
    addEventListener(name, listener) { this.listeners[name] = listener; }
    emit(name, event = {}) { return this.listeners[name]?.({preventDefault() {}, ...event}); }
    scrollIntoView() { this.scrolled = true; }
    focus() { this.focused = true; }
    append(...children) { children.forEach(child => {child.parent = this;}); this.children.push(...children); }
    remove() { this.removed = true; if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); }
    replaceChildren() { this.children = []; }
    setAttribute(name, value) { this.attributes[name] = value; }
    removeAttribute(name) { delete this.attributes[name]; delete this[name]; }
    showModal() { this.open = true; }
    close() { this.open = false; }
    getBoundingClientRect() { return {width:400, height:600}; }
  }
  const ids = Object.fromEntries(['patient-form', 'camera-preview', 'start-camera', 'capture-photo', 'stop-camera',
    'camera-status', 'submit-status', 'submit-button', 'photo-previews', 'id_consent_confirmed', 'camera-dialog',
    'camera-stage', 'camera-frame', 'camera-dialog-status', 'camera-session-count', 'camera-staged', 'confirm-photos',
    'camera-torch', 'camera-photo-flash', 'camera-android-light-help', 'camera-zoom-out', 'camera-zoom-in', 'camera-zoom-value', 'camera-flip'].map(id => [id, new Element()]));
  ids['patient-form'].action = 'https://clinic.example.test/submit-patient-details/';
  ids['patient-form'].dataset = {uploadsEnabled: String(uploadsEnabled)};
  ids['patient-form'].reportValidity = () => true;
  ids['camera-preview'].videoWidth = 4096;
  ids['camera-preview'].videoHeight = 3072;
  ids['camera-preview'].play = async () => {};
  ids['id_consent_confirmed'].checked = true;
  const state = {cameraCalls:0, stops:0, urls:[], revoked:[], submissions:[], canvases:[], frames:[], navigations:[],
    capabilities:{}, settings:{zoom:1, torch:false}, controls:[], requests:[], supportedConstraints:{}};
  const document = new Element();
  document.getElementById = id => ids[id];
  document.createElement = name => {
    const element = new Element();
    if (name === 'canvas') {
      element.getContext = () => ({
        setTransform(...args) {element.transform = args;},
        drawImage(...args) {element.drawArgs = args.slice(1);},
      });
      element.toBlob = callback => {
        state.frames.push({width:element.width, height:element.height, drawArgs:element.drawArgs});
        const blob = new Blob(['synthetic-camera-data'], {type:'image/jpeg'});
        if (state.deferCapture) state.finishCapture = () => callback(blob);
        else callback(blob);
      };
      state.canvases.push(element);
    }
    return element;
  };
  const window = new Element();
  window.isSecureContext = true;
  window.location = {assign: url => state.navigations.push(url)};
  const track = {stop: () => state.stops++, getCapabilities: () => state.capabilities,
    getSettings: () => state.settings, getConstraints: () => ({}),
    applyConstraints: async constraints => {
      state.controls.push(constraints);
      for (const setting of constraints.advanced || []) Object.assign(state.settings, setting);
      if (constraints.torch !== undefined) state.settings.torch = typeof constraints.torch === 'object' ? constraints.torch.exact : constraints.torch;
    }};
  const stream = {getTracks: () => [track], getVideoTracks: () => [track]};
  const navigator = {userAgent, mediaDevices: {getSupportedConstraints: () => state.supportedConstraints, getUserMedia: async request => {
    state.cameraCalls++; state.requests.push(request); return stream;
  }}};
  class MemoryURL extends URL {
    static createObjectURL() { const url = `blob:${state.urls.length}`; state.urls.push(url); return url; }
    static revokeObjectURL(url) { state.revoked.push(url); }
  }
  class MemoryFormData {
    constructor() { this.fields = []; }
    append(...args) { this.fields.push(args); }
  }
  state.response = {redirected:true, url:'https://clinic.example.test' + confirmationPath};
  const context = {document, window, navigator, URL:MemoryURL, FormData:MemoryFormData, Blob, AbortController,
    setTimeout, clearTimeout, TypeError,
    fetch: async (url, options) => {state.submissions.push(options); if (state.fetchError) throw state.fetchError; return state.response;}};
  vm.runInNewContext(source, context);
  return {ids, state, window, document, navigator, stream};
}

test('upright phone crops a wide feed consistently and releases its orientation lock', async () => {
  const b = browser();
  const events = [];
  b.window.matchMedia = () => ({matches:true});
  b.window.screen = {orientation:{
    lock: async mode => events.push(mode),
    unlock: () => events.push('unlock'),
  }};
  b.document.fullscreenEnabled = true;
  b.document.documentElement = {requestFullscreen: async () => {
    b.document.fullscreenElement = b.document.documentElement;
  }};
  b.document.exitFullscreen = async () => { b.document.fullscreenElement = null; };
  await b.ids['start-camera'].emit('click');
  assert.deepEqual(events, ['portrait']);
  const frame = b.ids['camera-frame'];
  assert.equal(parseFloat(frame.style.width) / parseFloat(frame.style.height), 3 / 4);
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [896,0,2304,3072,0,0,1536,2048]);
  b.ids['confirm-photos'].emit('click');
  assert.deepEqual(events, ['portrait', 'unlock']);
  assert.equal(b.document.fullscreenElement, null);
});

test('a denied rotation lock keeps the portrait crop across viewport changes', async () => {
  const b = browser();
  b.window.matchMedia = () => ({matches:true});
  b.window.screen = {orientation:{lock: async () => { throw new Error('Unsupported'); }}};
  await b.ids['start-camera'].emit('click');
  b.window.matchMedia = query => ({matches:query === '(pointer: coarse)'});
  b.window.emit('resize');
  await b.ids['capture-photo'].emit('click');
  assert.equal(b.state.frames[0].height, 2048);
  assert.equal(b.state.frames[0].width, 1536);
  b.ids['stop-camera'].emit('click');
});

async function captureAndConfirm(b, count = 1) {
  await b.ids['start-camera'].emit('click');
  for (let index = 0; index < count; index++) await b.ids['capture-photo'].emit('click');
  b.ids['confirm-photos'].emit('click');
}

async function waitFor(predicate, timeout = 3000) {
  const deadline = Date.now() + timeout;
  while (!predicate()) {
    assert.ok(Date.now() < deadline, 'Timed out waiting for camera controls');
    await new Promise(resolve => setTimeout(resolve, 10));
  }
}

function testCamera(b, id, capabilities, facing = 'environment') {
  const settings = {deviceId:id, facingMode:facing, zoom:1, torch:false, width:2048, height:1536};
  const track = {
    label: facing === 'environment' ? 'Back camera' : 'Front camera',
    stopped:false,
    stop() { this.stopped = true; b.state.stops++; },
    getCapabilities: () => capabilities,
    getSettings: () => settings,
    getConstraints: () => ({}),
    applyConstraints: async constraints => {
      b.state.controls.push(constraints);
      for (const value of constraints.advanced || []) Object.assign(settings, value);
      if (constraints.torch !== undefined) settings.torch = constraints.torch?.exact ?? constraints.torch;
    },
  };
  return {track, settings, stream:{getTracks:() => [track], getVideoTracks:() => [track]}};
}

function enablePhotoFlash(b, options = {}) {
  const original = new Blob(['synthetic-still-photo'], {type:'image/jpeg'});
  const bitmap = {width:4000, height:2250, closed:false, close() { this.closed = true; }};
  const calls = [];
  b.window.ImageCapture = class {
    constructor(track) { assert.ok(track); }
    async getPhotoCapabilities() { return {fillLightMode:options.modes || ['off', 'flash']}; }
    async takePhoto(settings) {
      calls.push(settings);
      if (options.capture) return options.capture();
      return original;
    }
  };
  b.window.createImageBitmap = async (blob, settings) => {
    assert.equal(blob, original);
    assert.equal(settings.imageOrientation, 'from-image');
    return bitmap;
  };
  return {bitmap, calls, original};
}

test('workspace capture accepts confirmation only under the same workspace', async () => {
  const b = browser();
  const workspace = '/workspaces/11111111-1111-4111-8111-111111111111';
  const confirmation = workspace + confirmationPath;
  b.ids['patient-form'].action = 'https://clinic.example.test' + workspace + '/submit-patient-details/';
  await captureAndConfirm(b);
  b.state.response = {status: 201, ok: true, json: async () => ({redirect_url: confirmationPath})};
  await b.ids['patient-form'].emit('submit');
  assert.deepEqual(b.state.navigations, []);
  b.state.response = {status: 201, ok: true, json: async () => ({redirect_url: confirmation})};
  await b.ids['patient-form'].emit('submit');
  assert.deepEqual(b.state.navigations, [confirmation]);
});

test('camera requires patient consent and secure context', async () => {
  const b = browser();
  b.ids.id_consent_confirmed.checked = false;
  await b.ids['start-camera'].emit('click');
  assert.equal(b.state.cameraCalls, 0);
  assert.match(b.ids['camera-status'].textContent, /consent/);
  b.ids.id_consent_confirmed.checked = true;
  b.window.isSecureContext = false;
  await b.ids['start-camera'].emit('click');
  assert.equal(b.state.cameraCalls, 0);
  assert.match(b.ids['camera-status'].textContent, /HTTPS/);
});

test('the tick adds only confirmed photographs to the upload queue', async () => {
  const b = browser();
  await b.ids['start-camera'].emit('click');
  assert.equal(b.ids['camera-dialog'].open, true);
  await b.ids['capture-photo'].emit('click');
  await b.ids['capture-photo'].emit('click');
  assert.equal(b.ids['camera-staged'].children.length, 2);
  assert.equal(b.ids['photo-previews'].children.length, 0);
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions.length, 0);
  b.ids['camera-staged'].children[0].children[1].emit('click');
  assert.deepEqual(b.state.revoked, ['blob:0']);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['camera-dialog'].open, false);
  assert.equal(b.ids['camera-staged'].children.length, 0);
  assert.equal(b.ids['photo-previews'].children.length, 1);
  assert.equal(b.state.stops, 1);
  assert.equal(b.ids['camera-preview'].srcObject, null);
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions[0].body.fields.length, 1);
  assert.deepEqual(b.state.revoked, ['blob:0','blob:1']);
  assert.equal(b.ids['photo-previews'].children.length, 0);
});

test('cancel and withdrawn consent erase unconfirmed and queued photos', async () => {
  const b = browser();
  await captureAndConfirm(b);
  await b.ids['start-camera'].emit('click');
  await b.ids['capture-photo'].emit('click');
  b.ids['stop-camera'].emit('click');
  assert.deepEqual(b.state.revoked, ['blob:1']);
  assert.equal(b.ids['photo-previews'].children.length, 1);
  await b.ids['start-camera'].emit('click');
  await b.ids['capture-photo'].emit('click');
  b.ids.id_consent_confirmed.checked = false;
  b.ids.id_consent_confirmed.emit('change');
  assert.deepEqual(b.state.revoked, ['blob:1','blob:2','blob:0']);
  assert.equal(b.ids['camera-staged'].children.length, 0);
  assert.equal(b.ids['photo-previews'].children.length, 0);
  assert.equal(b.state.stops, 3);
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions.length, 0);
});

test('closing the camera while permission is pending stops any late stream', async () => {
  const b = browser();
  let finishPermission;
  b.navigator.mediaDevices.getUserMedia = () => new Promise(resolve => {finishPermission = resolve;});
  const opening = b.ids['start-camera'].emit('click');
  b.ids['stop-camera'].emit('click');
  finishPermission(b.stream);
  await opening;
  assert.equal(b.state.stops, 1);
  assert.equal(b.ids['camera-preview'].srcObject, null);
  assert.equal(b.ids['camera-dialog'].open, false);
  assert.equal(b.ids['capture-photo'].disabled, true);
});

test('backgrounding during image encoding discards a late photograph and clears the canvas', async () => {
  const b = browser();
  b.state.deferCapture = true;
  await b.ids['start-camera'].emit('click');
  const taking = b.ids['capture-photo'].emit('click');
  b.document.hidden = true;
  b.document.emit('visibilitychange');
  assert.equal(b.state.canvases[0].width, 0);
  b.state.finishCapture();
  await taking;
  assert.equal(b.state.urls.length, 0);
  assert.equal(b.state.stops, 1);
  assert.equal(b.ids['camera-staged'].children.length, 0);
});

function pinchToDouble(b) {
  const frame = b.ids['camera-frame'];
  frame.emit('pointerdown', {pointerType:'touch', pointerId:1, clientX:0, clientY:0});
  frame.emit('pointerdown', {pointerType:'touch', pointerId:2, clientX:100, clientY:0});
  frame.emit('pointermove', {pointerType:'touch', pointerId:2, clientX:200, clientY:0});
  frame.emit('pointerup', {pointerId:2});
  frame.emit('pointerup', {pointerId:1});
}

test('pinch zoom uses a matching digital crop when hardware zoom is unavailable', async () => {
  const b = browser();
  await b.ids['start-camera'].emit('click');
  assert.equal(b.ids['camera-torch'].disabled, true);
  pinchToDouble(b);
  assert.match(b.ids['camera-zoom-value'].textContent, /2.*digital/);
  assert.equal(b.ids['camera-preview'].style.transform, 'scale(2)');
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [1024,768,2048,1536,0,0,2048,1536]);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['camera-preview'].style.transform, 'scale(1)');
});

test('camera zoom and flashlight use separate hardware constraints with verified state', async () => {
  const b = browser();
  b.state.supportedConstraints = {zoom:true};
  b.state.capabilities = {zoom:{min:1,max:4,step:0.1}, torch:true};
  await b.ids['start-camera'].emit('click');
  assert.equal(b.state.requests[0].video.zoom, undefined);
  assert.equal(b.ids['camera-torch'].disabled, false);
  pinchToDouble(b);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(b.state.settings.zoom, 2);
  const turningOn = b.ids['camera-torch'].emit('click');
  assert.equal(b.ids['camera-torch'].attributes['aria-pressed'], 'false');
  assert.match(b.ids['camera-torch'].textContent, /Turning on/);
  await turningOn;
  assert.equal(b.state.settings.torch, true);
  assert.equal(b.state.settings.zoom, 2);
  assert.equal(b.ids['camera-torch'].attributes['aria-pressed'], 'true');
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [0,0,4096,3072,0,0,2048,1536]);
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.state.settings.torch, false);
  assert.equal(b.ids['camera-torch'].attributes['aria-pressed'], 'false');
  assert.equal(b.state.controls.some(constraints => constraints.advanced?.some(setting => 'zoom' in setting) &&
    constraints.advanced.some(setting => 'torch' in setting)), false);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.state.stops, 1);
  assert.equal(b.ids['camera-torch'].attributes['aria-pressed'], 'false');
});

test('flashlight capability is checked again after the video starts streaming', async () => {
  const b = browser();
  b.state.supportedConstraints = {torch:true};
  b.state.settings.facingMode = 'environment';
  let reads = 0;
  b.stream.getVideoTracks()[0].getCapabilities = () => ++reads < 3 ? {} : {torch:true};
  await b.ids['start-camera'].emit('click');
  assert.ok(reads >= 3);
  assert.equal(b.state.cameraCalls, 1);
  assert.equal(b.ids['camera-torch'].disabled, false);
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight off');
});

test('a low-resolution stream is upgraded on the same camera with its original proportions', async () => {
  const b = browser();
  const rear = testCamera(b, 'rear-normal', {width:{max:2560},height:{max:1920}});
  Object.assign(rear.settings, {width:640,height:480});
  const video = b.ids['camera-preview'];
  Object.assign(video, {videoWidth:640,videoHeight:480});
  rear.track.applyConstraints = async constraints => {
    b.state.controls.push(constraints);
    Object.assign(rear.settings, {width:constraints.width.ideal,height:constraints.height.ideal});
    Object.assign(video, {videoWidth:rear.settings.width,videoHeight:rear.settings.height});
  };
  b.navigator.mediaDevices.getUserMedia = async request => {
    b.state.requests.push(request);
    return rear.stream;
  };
  await captureAndConfirm(b);
  assert.equal(b.state.requests.length, 1);
  assert.equal(b.state.controls[0].deviceId.exact, 'rear-normal');
  assert.equal(b.state.controls[0].aspectRatio.exact, 4/3);
  assert.equal(b.state.controls[0].zoom, undefined);
  assert.deepEqual(b.state.frames[0].drawArgs, [0,0,2560,1920,0,0,2048,1536]);
});

test('a rejected resolution upgrade leaves the original stream available for capture', async () => {
  const b = browser();
  const rear = testCamera(b, 'rear-normal', {width:{max:1920},height:{max:1080}});
  Object.assign(rear.settings, {width:640,height:360});
  Object.assign(b.ids['camera-preview'], {videoWidth:640,videoHeight:360});
  rear.track.applyConstraints = async () => { throw new Error('Unsupported resolution'); };
  b.navigator.mediaDevices.getUserMedia = async () => rear.stream;
  await captureAndConfirm(b);
  assert.equal(b.state.frames[0].width, 640);
  assert.equal(b.state.frames[0].height, 360);
  assert.equal(b.ids['photo-previews'].children.length, 1);
});

test('each opening keeps the original rear camera without probing alternate lenses', async () => {
  const b = browser();
  b.state.supportedConstraints = {zoom:true,torch:true};
  b.navigator.mediaDevices.enumerateDevices = async () => {
    assert.fail('Camera selection must not enumerate alternate lenses');
  };
  b.navigator.mediaDevices.getUserMedia = async request => {
    b.state.requests.push(request);
    const id = b.state.requests.length === 1 ? 'rear-normal' : request.video.deviceId?.exact || 'rear-wide';
    return testCamera(b, id, {torch:false}).stream;
  };
  await captureAndConfirm(b);
  await b.ids['start-camera'].emit('click');
  assert.equal(b.state.requests.length, 2);
  assert.equal(b.state.requests[0].video.facingMode.ideal, 'environment');
  assert.equal(b.state.requests[1].video.deviceId.exact, 'rear-normal');
  assert.ok(b.state.requests.every(request => request.video.zoom === undefined));
  assert.ok(b.state.requests.every(request => request.video.width === undefined &&
    request.video.height === undefined && request.video.aspectRatio === undefined));
  assert.equal(b.ids['camera-zoom-value'].textContent, '1\u00d7 digital');
  assert.equal(b.ids['camera-flip'].attributes['aria-label'], 'Switch to front camera');
});

test('opening preserves the camera-selected optical zoom until user input', async () => {
  const b = browser();
  b.state.capabilities = {zoom:{min:0.5,max:4,step:0.1}, torch:true};
  b.state.settings.zoom = 0.5;
  await b.ids['start-camera'].emit('click');
  assert.equal(b.state.settings.zoom, 0.5);
  assert.equal(b.ids['camera-zoom-value'].textContent, '0.5\u00d7');
  assert.equal(b.state.controls.length, 0);
  assert.equal(b.state.cameraCalls, 1);
  b.ids['camera-zoom-in'].emit('click');
  await waitFor(() => !b.ids['capture-photo'].disabled);
  assert.ok(b.state.settings.zoom > 0.5);
});

test('rear camera with missing torch metadata can attempt and verify the light', async () => {
  const b = browser();
  b.state.settings.facingMode = 'environment';
  b.state.capabilities = {};
  await b.ids['start-camera'].emit('click');
  assert.equal(b.ids['camera-torch'].textContent, 'Try flashlight');
  assert.equal(b.ids['camera-torch'].disabled, false);
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight on');
  assert.equal(b.state.settings.torch, true);
});

test('ignored advanced torch request retries a required torch constraint', async () => {
  const b = browser();
  b.state.capabilities = {torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = async constraints => {
    b.state.controls.push(constraints);
    // This browser silently accepts advanced constraints but only changes the light for the required form.
    if (constraints.torch?.exact !== undefined) b.state.settings.torch = constraints.torch.exact;
  };
  await b.ids['start-camera'].emit('click');
  await b.ids['camera-torch'].emit('click');
  assert.deepEqual(JSON.parse(JSON.stringify(b.state.controls[0])), {advanced:[{torch:true}]});
  assert.equal(b.state.controls[1].torch.exact, true);
  assert.equal(b.state.settings.torch, true);
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight on');
});

test('a delayed torch capability is refreshed at the user request without changing lens', async () => {
  const b = browser();
  b.state.settings.facingMode = 'environment';
  await b.ids['start-camera'].emit('click');
  assert.equal(b.ids['camera-torch'].textContent, 'Try flashlight');
  b.state.capabilities = {torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = async constraints => {
    b.state.controls.push(constraints);
    if (constraints.torch === true) b.state.settings.torch = true;
  };
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight on');
  assert.equal(b.state.cameraCalls, 1);
  assert.equal(b.state.controls.length, 3);
  assert.equal(b.state.controls[2].torch, true);
});

test('a torch-only command that reduces the camera resolution retries with capture constraints', async () => {
  const b = browser();
  b.state.capabilities = {torch:true};
  b.state.settings.width = 2048;
  b.state.settings.height = 1536;
  b.stream.getVideoTracks()[0].applyConstraints = async constraints => {
    b.state.controls.push(constraints);
    if (constraints.torch?.exact === true && constraints.width && constraints.height) {
      b.state.settings.width = constraints.width.ideal;
      b.state.settings.height = constraints.height.ideal;
      b.state.settings.torch = true;
    } else {
      b.state.settings.width = 640;
      b.state.settings.height = 480;
      b.state.settings.torch = true;
    }
  };
  await b.ids['start-camera'].emit('click');
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.state.controls.length, 2);
  assert.equal(b.state.controls[1].torch.exact, true);
  assert.equal(b.state.settings.width, 2048);
  assert.equal(b.ids['camera-torch'].attributes['aria-pressed'], 'true');
});

test('a resolved torch promise cannot falsely show the flashlight on', async () => {
  const b = browser();
  b.state.capabilities = {torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = async constraints => {b.state.controls.push(constraints);};
  await b.ids['start-camera'].emit('click');
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.state.settings.torch, false);
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight unverified');
  assert.equal(b.ids['camera-torch'].attributes['aria-pressed'], 'mixed');
  assert.match(b.ids['camera-dialog-status'].textContent, /did not confirm/);
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight off');
  assert.equal(b.ids['camera-torch'].attributes['aria-pressed'], 'false');
});

test('hardware zoom extinguishing the torch restores light and switches to digital crop', async () => {
  const b = browser();
  b.state.capabilities = {zoom:{min:1,max:4,step:0.1},torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = async constraints => {
    b.state.controls.push(constraints);
    for (const setting of constraints.advanced || []) {
      if ('zoom' in setting) b.state.settings.torch = false;
      Object.assign(b.state.settings, setting);
    }
  };
  await b.ids['start-camera'].emit('click');
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.state.settings.torch, true);
  pinchToDouble(b);
  await waitFor(() => !b.ids['capture-photo'].disabled);
  assert.equal(b.state.settings.torch, true);
  assert.equal(b.state.settings.zoom, 1);
  assert.match(b.ids['camera-zoom-value'].textContent, /2.*digital/);
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [1024,768,2048,1536,0,0,2048,1536]);
});

test('a failed flashlight request stays on the original rear camera and preserves staged photos', async () => {
  const b = browser();
  b.state.capabilities = {zoom:{min:1,max:4,step:0.1},torch:true};
  b.state.supportedConstraints = {zoom:true,torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = async () => {};
  await b.ids['start-camera'].emit('click');
  await b.ids['capture-photo'].emit('click');
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.state.cameraCalls, 1);
  assert.equal(b.state.stops, 0);
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight unverified');
  assert.equal(b.ids['camera-staged'].children.length, 1);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['photo-previews'].children.length, 1);
});

test('flipping front and back preserves staged photos and returns to the original rear camera', async () => {
  const b = browser();
  const primary = testCamera(b,'rear-1',{torch:true});
  const front = testCamera(b,'front-1',{},'user');
  b.navigator.mediaDevices.getUserMedia = async request => {
    b.state.requests.push(request);
    if (request.video.facingMode.exact === 'user') return front.stream;
    if (b.state.requests.length === 1) return primary.stream;
    return testCamera(b, request.video.deviceId?.exact || 'rear-wide', {torch:true}).stream;
  };
  await b.ids['start-camera'].emit('click');
  await b.ids['capture-photo'].emit('click');
  await b.ids['camera-flip'].emit('click');
  assert.equal(primary.track.stopped, true);
  assert.equal(front.track.stopped, false);
  assert.equal(b.ids['camera-flip'].attributes['aria-label'], 'Switch to rear camera');
  assert.equal(b.ids['camera-preview'].style.transform, 'scale(-1, 1)');
  assert.equal(b.state.canvases[0].transform, undefined);
  assert.equal(b.ids['camera-torch'].disabled, true);
  assert.equal(b.ids['camera-staged'].children.length, 1);
  await b.ids['camera-flip'].emit('click');
  assert.equal(front.track.stopped, true);
  assert.equal(b.ids['camera-preview'].style.transform, 'scale(1)');
  assert.equal(b.state.requests[2].video.deviceId.exact, 'rear-1');
  assert.equal(b.state.requests[2].video.facingMode.exact, 'environment');
  assert.ok(b.state.requests.every(request => request.video.width === undefined &&
    request.video.height === undefined && request.video.aspectRatio === undefined && request.video.zoom === undefined));
  await b.ids['camera-flip'].emit('click');
  await b.ids['capture-photo'].emit('click');
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['photo-previews'].children.length, 2);
  await b.ids['start-camera'].emit('click');
  assert.equal(b.state.requests[4].video.facingMode.ideal, 'environment');
  assert.equal(b.state.requests[4].video.deviceId.exact, 'rear-1');
});

test('front preview and capture are mirrored while preserving native proportions', async () => {
  const b = browser();
  const rear = testCamera(b,'rear-1',{torch:true});
  const front = testCamera(b,'front-1',{zoom:{min:0.5,max:4,step:0.1}},'user');
  front.settings.zoom = 0.8;
  b.navigator.mediaDevices.getUserMedia = async request => {
    if (request.video.facingMode.exact === 'user') {
      b.ids['camera-preview'].videoWidth = 1080;
      b.ids['camera-preview'].videoHeight = 1920;
      return front.stream;
    }
    return rear.stream;
  };
  await b.ids['start-camera'].emit('click');
  await b.ids['camera-flip'].emit('click');
  assert.equal(front.settings.zoom, 0.8);
  assert.equal(b.state.controls.length, 0);
  const width = parseFloat(b.ids['camera-frame'].style.width);
  const height = parseFloat(b.ids['camera-frame'].style.height);
  assert.equal(width / height, 1080 / 1920);
  assert.equal(b.ids['camera-preview'].style.transform, 'scale(-1, 1)');
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.canvases[0].transform, [-1,0,0,1,1080,0]);
  assert.deepEqual(b.state.frames[0].drawArgs, [0,0,1080,1920,0,0,1080,1920]);
});

test('canceling during a front-camera flip releases a late permission result', async () => {
  const b = browser();
  const primary = testCamera(b,'rear-1',{torch:true});
  const front = testCamera(b,'front-1',{},'user');
  let finishFront;
  b.navigator.mediaDevices.getUserMedia = async request => {
    if (request.video.facingMode.exact === 'user') return new Promise(resolve => {finishFront = resolve;});
    return primary.stream;
  };
  await b.ids['start-camera'].emit('click');
  const flipping = b.ids['camera-flip'].emit('click');
  await waitFor(() => !!finishFront);
  assert.equal(primary.track.stopped, true);
  b.ids['stop-camera'].emit('click');
  finishFront(front.stream);
  await flipping;
  assert.equal(front.track.stopped, true);
  assert.equal(b.ids['camera-preview'].srcObject, null);
  assert.equal(b.ids['camera-dialog'].open, false);
  assert.equal(b.state.urls.length, 0);
});

test('an unavailable front camera restores the same rear camera', async () => {
  const b = browser();
  const primary = testCamera(b,'rear-normal',{torch:true});
  const restored = testCamera(b,'rear-normal',{torch:true});
  b.navigator.mediaDevices.getUserMedia = async request => {
    b.state.requests.push(request);
    if (request.video.facingMode.exact === 'user') throw Error('No front camera');
    if (b.state.requests.length === 1) return primary.stream;
    assert.equal(request.video.deviceId.exact, 'rear-normal');
    return restored.stream;
  };
  await b.ids['start-camera'].emit('click');
  await b.ids['capture-photo'].emit('click');
  await b.ids['camera-flip'].emit('click');
  assert.equal(b.state.requests.length, 3);
  assert.equal(primary.track.stopped, true);
  assert.equal(b.ids['camera-preview'].srcObject, restored.stream);
  assert.equal(b.ids['camera-flip'].attributes['aria-label'], 'Switch to front camera');
  assert.equal(b.ids['camera-staged'].children.length, 1);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['photo-previews'].children.length, 1);
});

test('failed camera switching keeps staged photographs available for confirmation', async () => {
  const b = browser();
  const primary = testCamera(b,'rear-1',{torch:true});
  let requests = 0;
  b.navigator.mediaDevices.getUserMedia = async () => {
    if (++requests === 1) return primary.stream;
    throw Error('Camera unavailable');
  };
  await b.ids['start-camera'].emit('click');
  await b.ids['capture-photo'].emit('click');
  await b.ids['camera-flip'].emit('click');
  assert.equal(primary.track.stopped, true);
  assert.equal(b.ids['camera-preview'].srcObject, null);
  assert.equal(b.ids['capture-photo'].disabled, true);
  assert.equal(b.ids['confirm-photos'].disabled, false);
  assert.equal(b.ids['camera-staged'].children.length, 1);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['photo-previews'].children.length, 1);
});

test('canceling a pending torch request prevents any further hardware attempts', async () => {
  const b = browser();
  b.state.capabilities = {torch:true};
  let finish;
  b.stream.getVideoTracks()[0].applyConstraints = constraints => {
    b.state.controls.push(constraints);
    return new Promise(resolve => {finish = resolve;});
  };
  await b.ids['start-camera'].emit('click');
  const turningOn = b.ids['camera-torch'].emit('click');
  await waitFor(() => typeof finish === 'function');
  b.ids['stop-camera'].emit('click');
  finish();
  await turningOn;
  assert.equal(b.state.controls.length, 1);
  assert.equal(b.state.stops, 1);
  assert.equal(b.ids['camera-torch'].disabled, true);
});

test('opening avoids unnecessary camera zoom permission', async () => {
  const b = browser();
  b.state.supportedConstraints = {zoom:true};
  b.navigator.permissions = {query: async () => ({state:'granted'})};
  const original = b.navigator.mediaDevices.getUserMedia;
  b.navigator.mediaDevices.getUserMedia = async request => {
    if (request.video.zoom) throw Object.assign(new Error('PTZ denied'), {name:'NotAllowedError'});
    return original(request);
  };
  await b.ids['start-camera'].emit('click');
  assert.equal(b.ids['capture-photo'].disabled, false);
  assert.match(b.ids['camera-zoom-value'].textContent, /digital/);
  assert.equal(b.state.requests[0].video.zoom, undefined);
});

test('failed hardware zoom falls back to digital zoom and allows a capture', async () => {
  const b = browser();
  b.state.capabilities = {zoom:{min:1,max:4,step:0.1},torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = async () => {throw new Error('unsupported');};
  await b.ids['start-camera'].emit('click');
  pinchToDouble(b);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(b.ids['camera-zoom-value'].textContent, /2.*digital/);
  assert.equal(b.ids['capture-photo'].disabled, false);
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [1024,768,2048,1536,0,0,2048,1536]);
});

test('rear camera with unknown flashlight support can capture after pinch without trying the light', async () => {
  const b = browser();
  b.state.settings.facingMode = 'environment';
  b.state.capabilities = {zoom:{min:1,max:4,step:0.1}};
  b.stream.getVideoTracks()[0].applyConstraints = async constraints => {
    b.state.controls.push(constraints);
    // This stream never confirms a flashlight or hardware zoom request.
  };
  await b.ids['start-camera'].emit('click');
  assert.equal(b.ids['camera-torch'].textContent, 'Try flashlight');
  pinchToDouble(b);
  assert.equal(b.state.controls.length, 0);
  assert.equal(b.ids['capture-photo'].disabled, false);
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [1024,768,2048,1536,0,0,2048,1536]);
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight unverified');
  assert.equal(b.ids['capture-photo'].disabled, false);
  await b.ids['capture-photo'].emit('click');
  assert.equal(b.ids['camera-staged'].children.length, 2);
  assert.equal(b.state.controls.some(request => request.advanced?.some(setting => 'zoom' in setting)), false);
});

test('rounded hardware zoom settles and enables the shutter without repeated requests', async () => {
  const b = browser();
  b.state.capabilities = {zoom:{min:1,max:4,step:0.1},torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = async constraints => {
    b.state.controls.push(constraints);
    assert.ok(b.state.controls.length <= 2, 'Repeated requests after camera rounded zoom');
    b.state.settings.zoom = constraints.advanced[0].zoom - 0.001;
  };
  await b.ids['start-camera'].emit('click');
  pinchToDouble(b);
  await waitFor(() => !b.ids['capture-photo'].disabled);
  assert.equal(b.state.controls.length, 1);
  assert.equal(b.state.settings.zoom, 1.999);
  await b.ids['capture-photo'].emit('click');
  assert.equal(b.state.frames.length, 1);
});

test('a stalled hardware zoom releases the shutter and uses digital crop', async () => {
  const b = browser();
  b.state.capabilities = {zoom:{min:1,max:4,step:0.1},torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = constraints => {
    b.state.controls.push(constraints);
    return new Promise(() => {});
  };
  await b.ids['start-camera'].emit('click');
  pinchToDouble(b);
  assert.equal(b.ids['capture-photo'].disabled, true);
  await waitFor(() => !b.ids['capture-photo'].disabled);
  assert.equal(b.state.controls.length, 1);
  assert.match(b.ids['camera-zoom-value'].textContent, /2.*digital/);
  assert.equal(b.ids['camera-torch'].disabled, true);
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [1024,768,2048,1536,0,0,2048,1536]);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.state.stops, 1);
});

test('a stalled flashlight attempt does not prevent capture or digital zoom', async () => {
  const b = browser();
  b.state.capabilities = {torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = constraints => {
    b.state.controls.push(constraints);
    return new Promise(() => {});
  };
  await b.ids['start-camera'].emit('click');
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.ids['camera-torch'].textContent, 'Flashlight unverified');
  assert.equal(b.state.controls.length, 1);
  pinchToDouble(b);
  assert.equal(b.ids['capture-photo'].disabled, false);
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [1024,768,2048,1536,0,0,2048,1536]);
});

test('portrait framing also applies to a wide flash still with digital zoom', async () => {
  const b = browser();
  b.window.matchMedia = () => ({matches:true});
  b.state.settings.facingMode = 'environment';
  enablePhotoFlash(b);
  await b.ids['start-camera'].emit('click');
  await waitFor(() => !b.ids['camera-photo-flash'].hidden);
  b.ids['camera-photo-flash'].emit('click');
  pinchToDouble(b);
  await b.ids['capture-photo'].emit('click');
  assert.deepEqual(b.state.frames[0].drawArgs, [1578.125,562.5,843.75,1125,0,0,844,1125]);
  b.ids['stop-camera'].emit('click');
});

test('a rear camera with still flash support offers flash at the shutter without switching lens', async () => {
  const b = browser();
  b.state.settings.facingMode = 'environment';
  const still = enablePhotoFlash(b);
  await b.ids['start-camera'].emit('click');
  await waitFor(() => !b.ids['camera-photo-flash'].hidden);
  assert.equal(b.ids['camera-photo-flash'].attributes['aria-pressed'], 'false');
  b.ids['camera-photo-flash'].emit('click');
  pinchToDouble(b);
  await b.ids['capture-photo'].emit('click');
  assert.equal(still.calls.length, 1);
  assert.equal(still.calls[0].fillLightMode, 'flash');
  assert.equal(b.state.cameraCalls, 1);
  assert.deepEqual(b.state.frames[0].drawArgs, [1250,562.5,1500,1125,0,0,1500,1125]);
  assert.equal(still.bitmap.closed, true);
  assert.equal(b.ids['camera-staged'].children.length, 1);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['photo-previews'].children.length, 1);
  await b.ids['patient-form'].emit('submit');
  const queued = b.state.submissions[0].body.fields.find(field => field[0] === 'patient_images');
  assert.notEqual(queued[1], still.original);
  assert.equal(queued[1].type, 'image/jpeg');
});

test('a browser with no still flash capability does not offer flash on capture', async () => {
  const b = browser();
  b.state.settings.facingMode = 'environment';
  const still = enablePhotoFlash(b, {modes:['off','auto']});
  await b.ids['start-camera'].emit('click');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(b.ids['camera-photo-flash'].hidden, true);
  await b.ids['capture-photo'].emit('click');
  assert.equal(still.calls.length, 0);
  assert.equal(b.state.frames.length, 1);
});

test('a failed flash capture leaves staged photos intact and enables normal capture', async () => {
  const b = browser();
  b.state.settings.facingMode = 'environment';
  enablePhotoFlash(b, {capture:async () => {throw Error('Flash unavailable');}});
  await b.ids['start-camera'].emit('click');
  await waitFor(() => !b.ids['camera-photo-flash'].hidden);
  await b.ids['capture-photo'].emit('click');
  b.ids['camera-photo-flash'].emit('click');
  await b.ids['capture-photo'].emit('click');
  assert.equal(b.ids['camera-staged'].children.length, 1);
  assert.equal(b.ids['camera-photo-flash'].hidden, true);
  assert.match(b.ids['camera-dialog-status'].textContent, /Flash capture failed/);
  assert.equal(b.ids['capture-photo'].disabled, false);
  await b.ids['capture-photo'].emit('click');
  assert.equal(b.ids['camera-staged'].children.length, 2);
});

test('canceling an in-flight flash capture discards its late image', async () => {
  const b = browser();
  b.state.settings.facingMode = 'environment';
  let finish;
  const still = enablePhotoFlash(b, {capture:() => new Promise(resolve => {finish = resolve;})});
  await b.ids['start-camera'].emit('click');
  await waitFor(() => !b.ids['camera-photo-flash'].hidden);
  b.ids['camera-photo-flash'].emit('click');
  const capturing = b.ids['capture-photo'].emit('click');
  b.ids['stop-camera'].emit('click');
  finish(still.original);
  await capturing;
  assert.equal(still.bitmap.closed, false);
  assert.equal(b.state.frames.length, 0);
  assert.equal(b.state.urls.length, 0);
  assert.equal(b.state.stops, 1);
});

test('a late decoded still image is released after camera cancellation', async () => {
  const b = browser();
  b.state.settings.facingMode = 'environment';
  const still = enablePhotoFlash(b);
  let finish;
  b.window.createImageBitmap = () => new Promise(resolve => {finish = resolve;});
  await b.ids['start-camera'].emit('click');
  await waitFor(() => !b.ids['camera-photo-flash'].hidden);
  b.ids['camera-photo-flash'].emit('click');
  const capturing = b.ids['capture-photo'].emit('click');
  await waitFor(() => typeof finish === 'function');
  b.ids['stop-camera'].emit('click');
  finish(still.bitmap);
  await capturing;
  assert.equal(still.bitmap.closed, true);
  assert.equal(b.state.urls.length, 0);
  assert.equal(b.state.frames.length, 0);
  assert.equal(b.state.stops, 1);
});

test('Android Quick Settings guidance appears when rear torch support is missing', async () => {
  const b = browser(true, 'Mozilla/5.0 (Linux; Android 15) Chrome');
  b.state.settings.facingMode = 'environment';
  await b.ids['start-camera'].emit('click');
  assert.equal(b.ids['camera-android-light-help'].hidden, false);
  await b.ids['capture-photo'].emit('click');
  assert.equal(b.ids['camera-android-light-help'].hidden, false);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['camera-android-light-help'].hidden, true);
});

test('Android Quick Settings guidance remains available even with reported torch support', async () => {
  const b = browser(true, 'Mozilla/5.0 (Linux; Android 15) Chrome');
  b.state.settings.facingMode = 'environment';
  b.state.capabilities = {torch:true};
  b.stream.getVideoTracks()[0].applyConstraints = async () => {};
  await b.ids['start-camera'].emit('click');
  assert.equal(b.ids['camera-android-light-help'].hidden, false);
  await b.ids['camera-torch'].emit('click');
  assert.equal(b.ids['camera-android-light-help'].hidden, false);
  assert.equal(b.ids['capture-photo'].disabled, false);
});

test('non-Android and front cameras do not show Android flashlight guidance', async () => {
  const ios = browser(true, 'Mozilla/5.0 (iPhone) Safari');
  ios.state.settings.facingMode = 'environment';
  await ios.ids['start-camera'].emit('click');
  assert.equal(ios.ids['camera-android-light-help'].hidden, true);
  const android = browser(true, 'Mozilla/5.0 (Linux; Android 15) Chrome');
  android.state.settings.facingMode = 'user';
  await android.ids['start-camera'].emit('click');
  assert.equal(android.ids['camera-android-light-help'].hidden, true);
});

test('the ten-photo limit covers both the confirmed queue and the current camera session', async () => {
  const b = browser();
  await captureAndConfirm(b, 9);
  await b.ids['start-camera'].emit('click');
  await b.ids['capture-photo'].emit('click');
  await b.ids['capture-photo'].emit('click');
  assert.equal(b.ids['camera-staged'].children.length, 1);
  assert.match(b.ids['camera-dialog-status'].textContent, /10 photographs/);
  b.ids['confirm-photos'].emit('click');
  assert.equal(b.ids['photo-previews'].children.length, 10);
  await b.ids['start-camera'].emit('click');
  assert.match(b.ids['camera-status'].textContent, /Remove a photo/);
  assert.equal(b.state.cameraCalls, 2);
  assert.equal(b.ids['camera-status'].focused, true);
});

test('capture resizes in memory, submits JPEG blobs and stops camera', async () => {
  const b = browser();
  await captureAndConfirm(b);
  assert.equal(b.state.frames[0].width, 2048);
  assert.equal(b.state.frames[0].height, 1536);
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions.length, 1);
  const [field, blob, filename] = b.state.submissions[0].body.fields[0];
  assert.equal(field, 'patient_images');
  assert.equal(blob.type, 'image/jpeg');
  assert.equal(filename, 'capture-1.jpg');
  assert.equal(b.state.stops, 1);
  assert.equal(b.state.revoked.length, 1);
  assert.deepEqual(b.state.navigations, ['https://clinic.example.test' + confirmationPath]);
});

test('remove prevents submitting deleted capture and revokes its preview', async () => {
  const b = browser();
  await captureAndConfirm(b);
  b.ids['photo-previews'].children[0].children[1].emit('click');
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions.length, 0);
  assert.equal(b.state.revoked.length, 1);
  assert.match(b.ids['submit-status'].textContent, /at least one/);
  assert.equal(b.ids['camera-status'].textContent, '0 photographs ready.');
});

test('photo count follows removal from four to one and the next capture', async () => {
  const b = browser();
  await captureAndConfirm(b, 4);
  assert.equal(b.ids['camera-status'].textContent, '4 photographs ready.');
  for (let i = 0; i < 3; i++) b.ids['photo-previews'].children[0].children[1].emit('click');
  assert.equal(b.ids['camera-status'].textContent, '1 photograph ready.');
  await captureAndConfirm(b);
  assert.equal(b.ids['camera-status'].textContent, '2 photographs ready.');
});

test('failed save preserves capture for safe retry and restores controls', async () => {
  const b = browser();
  b.state.response = {redirected:false, status:503};
  await captureAndConfirm(b);
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.ids['submit-button'].disabled, false);
  assert.equal(b.state.revoked.length, 0);
  assert.match(b.ids['submit-status'].textContent, /try again/);
  b.state.response = {redirected:true, url:'https://clinic.example.test' + confirmationPath};
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions[1].body.fields.length, 1);
});

test('login redirect is not treated as successful save', async () => {
  const b = browser();
  b.state.response = {redirected:true, url:'https://clinic.example.test/accounts/google/login/'};
  await captureAndConfirm(b);
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.navigations.length, 0);
  assert.equal(b.state.revoked.length, 0);
  assert.match(b.ids['submit-status'].textContent, /sign in again/);
});

test('JSON save opens a persistent private confirmation page', async () => {
  const b = browser();
  b.state.response = {status:201, json:async () => ({redirect_url:confirmationPath})};
  await captureAndConfirm(b);
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions[0].headers.Accept, 'application/json');
  assert.deepEqual(b.state.navigations, [confirmationPath]);
  assert.equal(b.state.revoked.length, 1);
});

test('backgrounding stops camera, leaving the page clears in-memory previews', async () => {
  const b = browser();
  await captureAndConfirm(b);
  await b.ids['start-camera'].emit('click');
  await b.ids['capture-photo'].emit('click');
  b.document.hidden = true;
  b.document.emit('visibilitychange');
  assert.equal(b.state.stops, 2);
  assert.equal(b.state.revoked.length, 1);
  assert.equal(b.ids['photo-previews'].children.length, 1);
  b.window.emit('pagehide');
  assert.equal(b.state.revoked.length, 2);
  assert.equal(b.ids['photo-previews'].children.length, 0);
});

test('preview allows camera capture but never sends an upload', async () => {
  const b = browser(false);
  await captureAndConfirm(b);
  assert.equal(b.state.cameraCalls, 1);
  assert.equal(b.ids['submit-button'].disabled, true);
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions.length, 0);
  assert.match(b.ids['submit-status'].textContent, /disabled in this preview/);
});


test('network errors and malformed responses retain photos and expose only plain retry guidance', async () => {
  for (const response of [
    {status:201, json:async () => { throw new SyntaxError('technical parser detail'); }},
    {status:201, json:async () => ({redirect_url:'https://other.example.test/'})},
    {status:500, redirected:false},
  ]) {
    const b = browser(); b.state.response = response;
    await captureAndConfirm(b);
    await b.ids['patient-form'].emit('submit');
    assert.match(b.ids['submit-status'].textContent, /Keep this page open and try again/);
    assert.doesNotMatch(b.ids['submit-status'].textContent, /parser|technical/);
    assert.equal(b.ids['submit-status'].scrolled, true);
    assert.equal(b.ids['submit-status'].focused, true);
    assert.equal(b.state.navigations.length, 0);
    assert.equal(b.state.revoked.length, 0);
    assert.equal(b.ids['submit-button'].disabled, false);
  }
});


test('lost connection gives plain retry guidance without discarding captures', async () => {
  const b = browser();
  b.state.fetchError = new TypeError('technical fetch failure');
  await captureAndConfirm(b);
  await b.ids['patient-form'].emit('submit');
  assert.match(b.ids['submit-status'].textContent, /Your photos are still here/);
  assert.doesNotMatch(b.ids['submit-status'].textContent, /technical/);
  assert.equal(b.state.revoked.length, 0);
  b.state.fetchError = null;
  b.state.response = {status:201, json:async () => ({redirect_url:confirmationPath})};
  await b.ids['patient-form'].emit('submit');
  assert.equal(b.state.submissions[1].body.fields.length, 1);
  assert.deepEqual(b.state.navigations, [confirmationPath]);
});
