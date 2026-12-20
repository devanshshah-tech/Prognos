(() => {
  'use strict';
  const form = document.getElementById('patient-form');
  const video = document.getElementById('camera-preview');
  const start = document.getElementById('start-camera');
  const capture = document.getElementById('capture-photo');
  const stop = document.getElementById('stop-camera');
  const dialog = document.getElementById('camera-dialog');
  const stage = document.getElementById('camera-stage');
  const frame = document.getElementById('camera-frame');
  const dialogStatus = document.getElementById('camera-dialog-status');
  const sessionCount = document.getElementById('camera-session-count');
  const stagedPreviews = document.getElementById('camera-staged');
  const confirm = document.getElementById('confirm-photos');
  const torch = document.getElementById('camera-torch');
  const switchRear = document.getElementById('camera-switch-rear');
  const zoomOut = document.getElementById('camera-zoom-out');
  const zoomIn = document.getElementById('camera-zoom-in');
  const zoomValue = document.getElementById('camera-zoom-value');
  const consent = document.getElementById('id_consent_confirmed');
  const status = document.getElementById('camera-status');
  const submitStatus = document.getElementById('submit-status');
  const submit = document.getElementById('submit-button');
  const previews = document.getElementById('photo-previews');
  const uploadsEnabled = form.dataset?.uploadsEnabled !== 'false';
  const retryMessage = "We couldn't confirm that the visit and photos were saved. Keep this page open and try again. Your photos are still here.";
  function showSaveStatus(message, state = 'error') {
    submitStatus.textContent = message;
    submitStatus.dataset.state = state;
    submitStatus.scrollIntoView?.({behavior:'smooth', block:'center'});
    if (state === 'error') submitStatus.focus?.({preventScroll:true});
  }
  function saveError(message) {
    const error = new Error(message); error.userMessage = message; return error;
  }
  function isConfirmationPath(path) {
    if (typeof path !== 'string') return false;
    const prefix = new URL(form.action).pathname + 'saved/';
    return path.startsWith(prefix) && /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}\/$/.test(path.slice(prefix.length));
  }
  const maxPhotos = 10;
  const digitalRange = {min:1, max:3, step:0.1};
  let camera = null;
  const photos = [];
  let saving = false;
  let uploadController = null;
  let pageInactive = false;
  const touches = new Map();
  let pinch = null;

  const baseVideoConstraints = {facingMode:{ideal:'environment'},width:{ideal:2048},height:{ideal:1536}};
  const pause = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

  function cameraIsCurrent(current) {
    return camera === current && !pageInactive && !document.hidden && consent.checked;
  }

  function trackSettings(track) {
    try { return track?.getSettings?.() || {}; }
    catch (error) { return {}; }
  }

  function trackCapabilities(track) {
    try { return track?.getCapabilities?.() || {}; }
    catch (error) { return {}; }
  }

  function supportsTorch(capabilities) {
    return capabilities.torch === true || (Array.isArray(capabilities.torch) &&
      capabilities.torch.includes(true) && capabilities.torch.includes(false));
  }

  function updatePhotoCount() {
    status.textContent = photos.length === 1 ? '1 photograph ready.' : `${photos.length} photographs ready.`;
  }

  function detachPreview(photo) {
    photo.img?.removeAttribute('src');
    photo.card?.remove();
    photo.img = null;
    photo.card = null;
  }

  function discardPhoto(photo) {
    detachPreview(photo);
    if (photo.url) URL.revokeObjectURL(photo.url);
    photo.url = null;
    photo.blob = null;
  }

  function discardPhotos(list) {
    list.splice(0).forEach(discardPhoto);
  }

  function showPreview(photo, list, container, staged) {
    const card = document.createElement('div');
    card.className = 'photo-card';
    const img = document.createElement('img');
    img.src = photo.url;
    img.alt = 'Captured clinical photograph';
    img.draggable = false;
    img.addEventListener('contextmenu', event => event.preventDefault());
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'secondary';
    remove.textContent = staged ? '\u00d7' : 'Remove';
    remove.setAttribute('aria-label', 'Remove photograph');
    remove.addEventListener('click', () => {
      if (saving) return;
      const index = list.indexOf(photo);
      if (index === -1) return;
      list.splice(index, 1);
      discardPhoto(photo);
      if (staged) {
        dialogStatus.textContent = 'Photograph removed.';
        updateCameraControls();
      } else updatePhotoCount();
    });
    card.append(img, remove);
    container.append(card);
    photo.card = card;
    photo.img = img;
  }

  function clampZoom(value, range) {
    const clamped = Math.max(range.min, Math.min(range.max, value));
    return Math.min(range.max, Math.max(range.min,
      Math.round((range.min + Math.round((clamped - range.min) / range.step) * range.step) * 1000) / 1000));
  }

  function zoomRange(current) {
    return current.hardwareZoom || digitalRange;
  }

  function updateCameraControls() {
    const ready = !!camera?.ready;
    const range = camera ? zoomRange(camera) : digitalRange;
    const zoom = camera?.zoom || 1;
    const taken = camera?.staged.length || 0;
    start.disabled = saving || !!camera;
    submit.disabled = saving || !!camera || !uploadsEnabled;
    capture.disabled = !ready || camera.capturing || camera.controlPending;
    confirm.disabled = !camera || !taken || camera.capturing || camera.switching;
    torch.disabled = !ready || !camera.torchCanTry || camera.controlPending || camera.capturing;
    if (!ready) torch.textContent = 'Flashlight';
    else if (!camera.torchCanTry) torch.textContent = 'Flashlight unavailable';
    else if (camera.torchChanging) torch.textContent = camera.torchOn ? 'Turning on...' : 'Turning off...';
    else if (camera.appliedTorch === true) torch.textContent = 'Flashlight on';
    else if (camera.torchAttempted && camera.appliedTorch === null) torch.textContent = 'Flashlight unverified';
    else if (camera.torchAvailable && camera.appliedTorch === false) torch.textContent = 'Flashlight off';
    else torch.textContent = 'Try flashlight';
    torch.setAttribute('aria-pressed', camera?.torchAttempted && camera.appliedTorch === null
      ? 'mixed' : String(camera?.appliedTorch === true));
    const hasAlternate = camera?.rearCameras?.some(device => device.id !== camera.deviceId);
    switchRear.hidden = !hasAlternate;
    switchRear.disabled = !hasAlternate || !ready || camera.controlPending || camera.capturing;
    zoomOut.disabled = !ready || camera.capturing || zoom <= range.min;
    zoomIn.disabled = !ready || camera.capturing || zoom >= range.max;
    zoomValue.textContent = `${Number(zoom.toFixed(2))}\u00d7${ready && !camera.hardwareZoom ? ' digital' : ''}`;
    sessionCount.textContent = `${taken} taken \u00b7 ${photos.length + taken}/${maxPhotos}`;
    confirm.textContent = taken ? `\u2713 Add ${taken} ${taken === 1 ? 'photo' : 'photos'}` : '\u2713 Add photos';
    video.style.transform = `scale(${camera?.digitalZoom || 1})`;
  }

  function resizeFrame() {
    if (!camera || !video.videoWidth || !video.videoHeight) return;
    const area = stage.getBoundingClientRect();
    if (!area.width || !area.height) return;
    const scale = Math.min(area.width / video.videoWidth, area.height / video.videoHeight);
    frame.style.width = `${video.videoWidth * scale}px`;
    frame.style.height = `${video.videoHeight * scale}px`;
  }

  function releaseStream(current) {
    const stream = current.stream;
    current.stream = null;
    current.track = null;
    if (video.srcObject === stream) video.srcObject = null;
    stream?.getTracks().forEach(track => track.stop());
  }

  function cameraDirection(settings, capabilities, label = '') {
    if (settings.facingMode === 'environment') return 'rear';
    if (settings.facingMode === 'user') return 'front';
    const facing = capabilities.facingMode;
    if (facing === 'environment') return 'rear';
    if (facing === 'user') return 'front';
    if (Array.isArray(facing) && facing.includes('environment') && !facing.includes('user')) return 'rear';
    if (Array.isArray(facing) && facing.includes('user') && !facing.includes('environment')) return 'front';
    if (/\b(back|rear|environment|world)\b/i.test(label)) return 'rear';
    if (/\b(front|selfie|user)\b/i.test(label)) return 'front';
    return '';
  }

  function currentDirection(current) {
    const direction = cameraDirection(trackSettings(current.track), current.capabilities, current.track?.label);
    if (direction) return direction;
    if (current.videoConstraints?.facingMode?.exact === 'environment' ||
        current.rearCameras?.some(device => device.id === current.deviceId)) return 'rear';
    return '';
  }

  function cameraDeviceId(current) {
    return trackSettings(current.track).deviceId || current.capabilities.deviceId || current.videoConstraints?.deviceId?.exact || '';
  }

  function restoreConstraints(current) {
    return {...current.videoConstraints, ...(current.deviceId ? {deviceId:{exact:current.deviceId}} : {})};
  }

  async function readStreamingCapabilities(current) {
    const track = current.track;
    let capabilities = trackCapabilities(track);
    // Chrome can report incomplete image-capture capabilities until frames are flowing.
    if (navigator.mediaDevices.enumerateDevices || navigator.mediaDevices.getSupportedConstraints?.().torch ||
        cameraDirection(trackSettings(track), capabilities, track.label) === 'rear') {
      for (let attempt = 0; attempt < 3 && !supportsTorch(capabilities); attempt++) {
        await pause(120);
        if (!cameraIsCurrent(current) || current.track !== track) return {};
        if (track.readyState === 'ended') break;
        capabilities = trackCapabilities(track);
      }
    }
    return capabilities;
  }

  async function openStream(current, constraints) {
    if (!cameraIsCurrent(current)) return false;
    releaseStream(current);
    const stream = await navigator.mediaDevices.getUserMedia({audio:false,video:constraints});
    if (!cameraIsCurrent(current)) {
      stream.getTracks().forEach(track => track.stop());
      if (camera === current) closeCamera();
      return false;
    }
    current.stream = stream;
    current.track = stream.getVideoTracks?.()[0] || stream.getTracks()[0];
    if (!current.track) { releaseStream(current); throw new Error('No camera track'); }
    current.videoConstraints = constraints;
    current.capabilities = {};
    video.srcObject = stream;
    try {
      await video.play();
      if (!cameraIsCurrent(current)) {
        if (camera === current) closeCamera();
        return false;
      }
      if (current.track.readyState === 'ended') throw new Error('Camera track ended');
      current.capabilities = await readStreamingCapabilities(current);
      if (!cameraIsCurrent(current)) {
        if (camera === current) closeCamera();
        return false;
      }
      if (current.track.readyState === 'ended') throw new Error('Camera track ended');
      current.deviceId = cameraDeviceId(current);
      return true;
    } catch (error) {
      if (camera === current) releaseStream(current);
      throw error;
    }
  }

  async function rearCameras(current) {
    let devices = [];
    try { devices = await navigator.mediaDevices.enumerateDevices?.() || []; }
    catch (error) { /* Some browsers do not expose additional camera choices. */ }
    if (!cameraIsCurrent(current)) return [];
    const rear = [];
    for (const device of devices) {
      if (device.kind !== 'videoinput' || !device.deviceId || rear.some(item => item.id === device.deviceId)) continue;
      const capabilities = trackCapabilities(device);
      if (cameraDirection({}, capabilities, device.label) !== 'rear') continue;
      rear.push({id:device.deviceId, torch:supportsTorch(capabilities)});
    }
    // Keep the active rear camera available as a return choice even if its label was omitted.
    if (current.deviceId && currentDirection(current) === 'rear' && !rear.some(device => device.id === current.deviceId)) {
      rear.push({id:current.deviceId, torch:supportsTorch(current.capabilities)});
    }
    return rear.sort((first, second) => Number(second.torch) - Number(first.torch));
  }

  async function openInitialCamera(current) {
    const requestZoom = navigator.mediaDevices.getSupportedConstraints?.().zoom === true;
    try {
      if (!await openStream(current, {...baseVideoConstraints,...(requestZoom ? {zoom:true} : {})})) return false;
    } catch (error) {
      if (!requestZoom || !cameraIsCurrent(current)) throw error;
      let basePermissionGranted = false;
      if (error.name === 'NotAllowedError') {
        try { basePermissionGranted = (await navigator.permissions?.query({name:'camera'}))?.state === 'granted'; }
        catch (permissionError) { /* Keep the browser's camera permission decision. */ }
      }
      if (!cameraIsCurrent(current) || (!basePermissionGranted && !['TypeError', 'OverconstrainedError'].includes(error.name))) throw error;
      if (!await openStream(current, baseVideoConstraints)) return false;
    }
    current.rearCameras = await rearCameras(current);
    if (!cameraIsCurrent(current)) return false;
    if (supportsTorch(current.capabilities) && currentDirection(current) !== 'front') return true;

    const original = restoreConstraints(current);
    const originalDevice = current.deviceId;
    const originalFront = currentDirection(current) === 'front';
    const candidates = current.rearCameras.filter(device => device.id !== originalDevice);
    const attempts = candidates.filter(device => device.torch).map(device => ({deviceId:{exact:device.id}}));
    // A zoom permission request can lead the browser to choose a different rear lens.
    const supported = navigator.mediaDevices.getSupportedConstraints?.() || {};
    if ((current.videoConstraints.zoom === true && (currentDirection(current) === 'rear' || candidates.length || supported.torch)) ||
        (originalFront && (candidates.length || supported.torch)) ||
        (!currentDirection(current) && supported.facingMode && supported.torch)) attempts.push({facingMode:{exact:'environment'}});
    attempts.push(...candidates.filter(device => !device.torch).map(device => ({deviceId:{exact:device.id}})));
    if (!attempts.length) return true;

    dialogStatus.textContent = 'Checking rear cameras for flashlight support...';
    const tried = new Set([originalDevice]);
    let fallbackRear = null;
    for (const alternative of attempts) {
      if (!cameraIsCurrent(current)) return false;
      if (alternative.deviceId && tried.has(alternative.deviceId.exact)) continue;
      try {
        if (!await openStream(current, {...baseVideoConstraints,...alternative})) return false;
        tried.add(current.deviceId);
        if (currentDirection(current) === 'front') continue;
        if (supportsTorch(current.capabilities)) return true;
        if (!fallbackRear && currentDirection(current) === 'rear') fallbackRear = restoreConstraints(current);
      } catch (error) {
        if (!cameraIsCurrent(current)) return false;
        if (['NotAllowedError', 'SecurityError'].includes(error.name)) break;
      }
    }
    // Preserve the original camera and its zoom capability if the alternatives do not improve torch support.
    return openStream(current, originalFront && fallbackRear ? fallbackRear : original);
  }

  function configureCamera(current) {
    const track = current.track;
    const capabilities = current.capabilities;
    const settings = trackSettings(track);
    const range = capabilities.zoom;
    current.hardwareZoom = null;
    current.zoom = current.digitalZoom = current.appliedZoom = 1;
    if (track.applyConstraints && Number.isFinite(range?.min) && range.min > 0 && Number.isFinite(range?.max) && range.max > range.min) {
      current.hardwareZoom = {min:range.min, max:range.max, step:Number.isFinite(range.step) && range.step > 0 ? range.step : 0.1};
      current.zoom = current.appliedZoom = clampZoom(settings.zoom || 1, current.hardwareZoom);
    }
    current.torchAvailable = !!track.applyConstraints && supportsTorch(capabilities);
    current.torchCanTry = !!track.applyConstraints && (current.torchAvailable || (currentDirection(current) !== 'front' &&
      (currentDirection(current) === 'rear' || settings.torch === true || navigator.mediaDevices.getSupportedConstraints?.().torch === true)));
    current.appliedTorch = current.torchCanTry && typeof settings.torch === 'boolean' ? settings.torch : null;
    current.torchOn = current.appliedTorch === true;
    current.torchPending = current.torchAttempted = current.torchChanging = false;
    let appliedConstraints = {};
    try { appliedConstraints = track.getConstraints?.() || {}; } catch (error) { /* Keep the requested video constraints. */ }
    const {zoom, torch: previousTorch, advanced, ...constraints} = {...current.videoConstraints,...appliedConstraints};
    current.baseConstraints = constraints;
    if (current.deviceId && currentDirection(current) === 'rear' && !current.rearCameras.some(device => device.id === current.deviceId)) {
      current.rearCameras.push({id:current.deviceId, torch:current.torchAvailable});
    }
    track.addEventListener?.('ended', () => {
      if (camera === current && current.track === track) closeCamera('Camera disconnected. Unconfirmed photographs were discarded.');
    });
    current.ready = true;
    dialogStatus.textContent = 'Pinch to zoom. Tap the shutter to take a photograph.';
    updateCameraControls();
    resizeFrame();
  }

  function closeCamera(message) {
    const current = camera;
    camera = null;
    touches.clear();
    pinch = null;
    if (current) {
      releaseStream(current);
      if (current.canvas) current.canvas.width = current.canvas.height = 0;
      discardPhotos(current.staged);
    }
    video.srcObject = null;
    stagedPreviews.replaceChildren();
    if (dialog.open) dialog.close();
    updateCameraControls();
    if (message) status.textContent = message;
  }

  function useDigitalZoom(current, requested, actual) {
    current.hardwareZoom = null;
    current.zoom = current.digitalZoom = clampZoom(requested / (actual || 1), digitalRange);
    dialogStatus.textContent = 'Camera zoom is limited. Digital zoom is available.';
  }

  async function verifyTorch(current, target) {
    const track = current.track;
    let matching = 0;
    // Some devices publish the new setting a little after applyConstraints resolves.
    for (let attempt = 0; attempt < 4; attempt++) {
      await pause(100);
      if (!cameraIsCurrent(current) || current.track !== track) return false;
      matching = trackSettings(track).torch === target ? matching + 1 : 0;
      if (matching >= 2) return true;
    }
    return false;
  }

  function resolutionReduced(before, after) {
    return before.width > 0 && before.height > 0 && after.width > 0 && after.height > 0 &&
      after.width * after.height < before.width * before.height;
  }

  async function requestTorch(current, target) {
    const track = current.track;
    const before = {...trackSettings(track)};
    // Apply the light independently. Reapplying camera presets/zoom in this call can extinguish the light.
    const attempts = [
      {advanced:[{torch:target}]},
      {...current.baseConstraints, torch:{exact:target}},
      {...current.baseConstraints, advanced:[{torch:target}]},
    ];
    let workingReducedResolution = null;
    current.torchResolutionReduced = false;
    for (let i = 0; i < attempts.length; i++) {
      if (!cameraIsCurrent(current) || current.track !== track) return false;
      try {
        await track.applyConstraints(attempts[i]);
      } catch (error) { continue; }
      if (!cameraIsCurrent(current) || current.track !== track) return false;
      if (await verifyTorch(current, target)) {
        current.torchResolutionReduced = resolutionReduced(before, trackSettings(track));
        if (i === attempts.length - 1 || !current.torchResolutionReduced) return true;
        workingReducedResolution = attempts[i];
      }
    }
    if (!workingReducedResolution || !cameraIsCurrent(current) || current.track !== track) return false;
    // If maintaining the original resolution failed, restore the command that had actually enabled the light.
    try { await track.applyConstraints(workingReducedResolution); }
    catch (error) { return false; }
    if (!cameraIsCurrent(current) || current.track !== track) return false;
    const verified = await verifyTorch(current, target);
    current.torchResolutionReduced = resolutionReduced(before, trackSettings(track));
    return verified;
  }

  async function applyHardwareZoom(current, zoom) {
    try {
      await current.track.applyConstraints({...current.baseConstraints, advanced:[{zoom}]});
    } catch (error) { return null; }
    const actual = trackSettings(current.track).zoom;
    return Number.isFinite(actual) && actual > 0 ? actual : zoom;
  }

  async function resetZoomForTorch(current) {
    const neutral = clampZoom(1, current.hardwareZoom);
    const actual = await applyHardwareZoom(current, neutral);
    if (!cameraIsCurrent(current)) return;
    current.appliedZoom = actual ?? current.appliedZoom;
    useDigitalZoom(current, current.zoom, current.appliedZoom);
  }

  async function retryTorchWithoutZoomPermission(current) {
    if (!current.videoConstraints.zoom || current.torchPlainRetried) return false;
    current.torchPlainRetried = true;
    const magnification = current.hardwareZoom ? current.zoom : current.digitalZoom * (current.appliedZoom || 1);
    const {zoom, ...standardRear} = restoreConstraints(current);
    const switched = await replaceCamera(current, standardRear, 'Retrying the flashlight with standard rear-camera settings...');
    if (!cameraIsCurrent(current) || !current.ready) return false;
    current.torchOn = true;
    current.torchChanging = true;
    current.torchAttempted = true;
    if (!switched || !current.torchCanTry) return false;
    const actual = trackSettings(current.track).zoom || 1;
    current.appliedZoom = actual;
    useDigitalZoom(current, magnification, actual);
    updateCameraControls();
    return requestTorch(current, true);
  }

  async function applyCameraControls(current) {
    if (current.controlPending || !current.track) return;
    current.controlPending = true;
    updateCameraControls();
    try {
      while (cameraIsCurrent(current) && current.ready && current.track) {
        const zoom = current.zoom;
        const torchOn = current.torchOn;
        const zoomChanged = current.hardwareZoom && zoom !== current.appliedZoom;
        const torchChanged = current.torchCanTry && current.torchPending;
        const restoreTorch = zoomChanged && current.torchCanTry && torchOn && current.appliedTorch === true;
        if (!zoomChanged && !torchChanged) break;
        if (zoomChanged) {
          const actual = await applyHardwareZoom(current, zoom);
          if (!cameraIsCurrent(current)) return;
          if (actual !== null) current.appliedZoom = actual;
          if (actual === null || (Math.abs(actual - zoom) > current.hardwareZoom.step / 2 && current.zoom === zoom)) {
            useDigitalZoom(current, current.zoom, current.appliedZoom);
          } else if (torchOn && current.appliedTorch === true && trackSettings(current.track).torch === false) {
            // Hardware zoom disabled a confirmed torch; keep subsequent pinch zoom in the preview/crop.
            await resetZoomForTorch(current);
            if (!cameraIsCurrent(current)) return;
          }
        }
        if (torchChanged || restoreTorch) {
          current.torchPending = false;
          current.torchChanging = true;
          updateCameraControls();
          let verified = await requestTorch(current, torchOn);
          if (!cameraIsCurrent(current)) return;
          if (!verified && torchOn && current.hardwareZoom && Math.abs(current.appliedZoom - clampZoom(1, current.hardwareZoom)) > current.hardwareZoom.step / 2) {
            await resetZoomForTorch(current);
            if (!cameraIsCurrent(current)) return;
            verified = await requestTorch(current, torchOn);
            if (!cameraIsCurrent(current)) return;
          }
          if (!verified && torchOn) {
            verified = await retryTorchWithoutZoomPermission(current);
            if (!cameraIsCurrent(current) || !current.ready) return;
          }
          current.torchChanging = false;
          current.torchAttempted = true;
          current.appliedTorch = verified ? torchOn : null;
          if (verified && torchOn) current.torchAvailable = true;
          const reportedZoom = trackSettings(current.track).zoom;
          if (current.hardwareZoom && Number.isFinite(reportedZoom) && reportedZoom > 0 &&
              Math.abs(reportedZoom - current.appliedZoom) > current.hardwareZoom.step / 2) {
            current.appliedZoom = reportedZoom;
            useDigitalZoom(current, current.zoom, reportedZoom);
          }
          if (!verified) dialogStatus.textContent = torchOn
            ? 'Camera did not confirm the flashlight. Tap again to switch it off, then retry or switch rear cameras.'
            : 'Camera did not confirm the flashlight is off. Retry or close the camera to release it.';
          else if (current.torchResolutionReduced) dialogStatus.textContent = 'Camera resolution changed. Check photograph detail before adding it.';
          else if (current.hardwareZoom) dialogStatus.textContent = 'Pinch to zoom. Tap the shutter to take a photograph.';
          else dialogStatus.textContent = 'Digital zoom is available. Tap the shutter to take a photograph.';
        }
      }
    } finally {
      current.torchChanging = false;
      current.controlPending = false;
      if (camera === current) updateCameraControls();
    }
  }

  function setZoom(value) {
    const current = camera;
    if (!current?.ready || current.capturing) return;
    current.zoom = clampZoom(value, zoomRange(current));
    if (current.hardwareZoom && current.torchAttempted && current.torchOn && current.appliedTorch === null) {
      // An unverified light may still be active. Avoid changing the hardware preset again.
      useDigitalZoom(current, current.zoom, current.appliedZoom);
    } else if (current.hardwareZoom) applyCameraControls(current);
    else current.digitalZoom = current.zoom;
    updateCameraControls();
  }

  zoomOut.addEventListener('click', () => {
    if (camera) setZoom(Math.min(camera.zoom / 1.25, camera.zoom - zoomRange(camera).step));
  });
  zoomIn.addEventListener('click', () => {
    if (camera) setZoom(Math.max(camera.zoom * 1.25, camera.zoom + zoomRange(camera).step));
  });
  torch.addEventListener('click', () => {
    if (!camera?.ready || !camera.torchCanTry || camera.controlPending || camera.capturing) return;
    // If an off request was unconfirmed, keep trying to turn the light off.
    camera.torchOn = camera.torchAttempted && camera.appliedTorch === null && !camera.torchOn ? false : !camera.torchOn;
    camera.torchPending = true;
    return applyCameraControls(camera);
  });

  async function replaceCamera(current, constraints, message) {
    const original = restoreConstraints(current);
    current.ready = false;
    current.switching = true;
    touches.clear();
    pinch = null;
    dialogStatus.textContent = message;
    updateCameraControls();
    try {
      if (await openStream(current, constraints)) {
        configureCamera(current);
        return true;
      }
    } catch (error) {
      if (!cameraIsCurrent(current)) return false;
      try {
        if (await openStream(current, original)) {
          configureCamera(current);
          dialogStatus.textContent = 'Unable to switch cameras. Previous camera restored.';
        }
      } catch (restoreError) {
        if (cameraIsCurrent(current)) {
          releaseStream(current);
          dialogStatus.textContent = current.staged.length
            ? 'Camera unavailable. Tap the tick to keep photographs already taken, or cancel.'
            : 'Camera unavailable. Close and reopen the camera to retry.';
        }
      }
    } finally {
      current.switching = false;
      if (cameraIsCurrent(current)) updateCameraControls();
    }
    return false;
  }

  switchRear.addEventListener('click', async () => {
    const current = camera;
    if (!current?.ready || current.capturing || current.controlPending || current.switching) return;
    const index = current.rearCameras.findIndex(device => device.id === current.deviceId);
    const next = current.rearCameras[(index + 1) % current.rearCameras.length];
    if (!next || next.id === current.deviceId) return;
    if (await replaceCamera(current, {...baseVideoConstraints,deviceId:{exact:next.id}}, 'Switching rear camera...')) {
      current.torchPlainRetried = false;
    }
  });
  function touchDistance() {
    const [first, second] = touches.values();
    return Math.hypot(first.x - second.x, first.y - second.y);
  }
  frame.addEventListener('pointerdown', event => {
    if (!camera?.ready || event.pointerType !== 'touch' || touches.size >= 2) return;
    touches.set(event.pointerId, {x:event.clientX, y:event.clientY});
    frame.setPointerCapture?.(event.pointerId);
    if (touches.size === 2) pinch = {distance:touchDistance(), zoom:camera.zoom};
  });
  frame.addEventListener('pointermove', event => {
    if (!touches.has(event.pointerId)) return;
    touches.set(event.pointerId, {x:event.clientX, y:event.clientY});
    if (pinch?.distance > 0 && touches.size === 2) setZoom(pinch.zoom * touchDistance() / pinch.distance);
  });
  function endTouch(event) {
    touches.delete(event.pointerId);
    pinch = null;
  }
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) frame.addEventListener(event, endTouch);
  for (const area of [frame, stagedPreviews, previews]) {
    area.addEventListener('contextmenu', event => event.preventDefault());
  }
  video.addEventListener('resize', resizeFrame);
  window.addEventListener('resize', resizeFrame);
  if (window.ResizeObserver) new window.ResizeObserver(resizeFrame).observe(stage);

  start.addEventListener('click', async () => {
    if (camera || saving || pageInactive) return;
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia || !dialog.showModal) {
      status.textContent = 'Camera requires HTTPS and a supported browser. Ask your administrator for help.';
      return;
    }
    if (!consent.checked) {
      status.textContent = 'Confirm patient consent before opening the camera.';
      return;
    }
    if (photos.length >= maxPhotos) {
      status.textContent = 'You have 10 photos ready. Remove a photo below before taking another.';
      status.scrollIntoView?.({behavior:'smooth', block:'center'});
      status.focus?.({preventScroll:true});
      return;
    }
    const current = {stream:null, track:null, ready:false, staged:[], capturing:false, controlPending:false,
      switching:false, rearCameras:[], capabilities:{}, zoom:1, digitalZoom:1, appliedZoom:1, hardwareZoom:null,
      torchAvailable:false, torchCanTry:false, torchOn:false, appliedTorch:null, torchPending:false, torchChanging:false, torchAttempted:false,
      torchPlainRetried:false};
    camera = current;
    dialogStatus.textContent = 'Opening camera...';
    updateCameraControls();
    try {
      dialog.showModal();
      if (await openInitialCamera(current)) configureCamera(current);
    } catch (error) {
      if (camera === current) closeCamera('Unable to open camera. Check camera permission and close other camera apps.');
    }
  });
  function cancelCamera() {
    const discarded = camera?.staged.length || 0;
    closeCamera();
    updatePhotoCount();
    if (discarded) status.textContent += ' Unconfirmed photographs discarded.';
  }
  stop.addEventListener('click', cancelCamera);
  dialog.addEventListener('cancel', event => { event.preventDefault(); cancelCamera(); });
  capture.addEventListener('click', async () => {
    const current = camera;
    if (!current?.ready || current.capturing || current.controlPending || !video.videoWidth || !video.videoHeight || saving) return;
    if (!consent.checked) {
      closeCamera('Patient consent is required.'); return;
    }
    if (photos.length + current.staged.length >= maxPhotos) {
      dialogStatus.textContent = 'Maximum of 10 photographs. Remove one before taking another.';
      dialogStatus.scrollIntoView?.({behavior:'smooth', block:'nearest'});
      dialogStatus.focus?.({preventScroll:true});
      return;
    }
    current.capturing = true;
    updateCameraControls();
    try {
      const canvas = document.createElement('canvas');
      current.canvas = canvas;
      const width = video.videoWidth / current.digitalZoom;
      const height = video.videoHeight / current.digitalZoom;
      const ratio = Math.min(1, 2048 / Math.max(width, height));
      canvas.width = Math.max(1, Math.round(width * ratio));
      canvas.height = Math.max(1, Math.round(height * ratio));
      canvas.getContext('2d').drawImage(video, (video.videoWidth-width)/2, (video.videoHeight-height)/2,
        width, height, 0, 0, canvas.width, canvas.height);
      const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', 0.9));
      canvas.width = canvas.height = 0;
      if (camera !== current || !consent.checked || pageInactive || document.hidden) return;
      if (!blob) throw new Error('Capture failed');
      const photo = {blob, url: URL.createObjectURL(blob)};
      try { showPreview(photo, current.staged, stagedPreviews, true); }
      catch (error) { discardPhoto(photo); throw error; }
      current.staged.push(photo);
      dialogStatus.textContent = photos.length + current.staged.length === maxPhotos
        ? '10 photographs taken. Tap the tick to add photos to the queue.' : 'Photograph taken. Continue capturing or tap the tick.';
    } catch (error) {
      if (camera === current) dialogStatus.textContent = 'Capture failed. Please try again.';
    } finally {
      if (current.canvas) current.canvas.width = current.canvas.height = 0;
      current.canvas = null;
      current.capturing = false;
      if (camera === current) updateCameraControls();
    }
  });
  confirm.addEventListener('click', () => {
    if (!camera || camera.capturing || camera.switching || !camera.staged.length || !consent.checked) return;
    for (const photo of camera.staged.splice(0)) {
      detachPreview(photo);
      photos.push(photo);
      showPreview(photo, photos, previews, false);
    }
    closeCamera();
    updatePhotoCount();
    status.scrollIntoView?.({behavior:'smooth', block:'nearest'});
    start.focus?.({preventScroll:true});
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!uploadsEnabled) { submitStatus.textContent = 'Saving is disabled in this preview. Use objects only to test the camera.'; return; }
    if (saving || pageInactive) return;
    if (camera) { dialogStatus.textContent = 'Tap the tick to add photographs to the queue before saving.'; return; }
    if (!form.reportValidity() || !consent.checked) return;
    if (!photos.length) { submitStatus.textContent = 'Take at least one photograph before submitting.'; return; }
    const data = new FormData(form);
    photos.forEach((photo, i) => data.append('patient_images', photo.blob, `capture-${i + 1}.jpg`));
    const controller = new AbortController();
    uploadController = controller;
    saving = true;
    consent.disabled = true;
    updateCameraControls();
    submit.textContent = 'Saving…';
    showSaveStatus('Uploading photos and saving the visit. Please keep this page open.', 'saving');
    const timeout = setTimeout(() => controller.abort(), 120000);
    try {
      const response = await fetch(form.action, {method:'POST', body:data, credentials:'same-origin', headers:{'Accept':'application/json'}, signal:controller.signal});
      if (uploadController !== controller || pageInactive) return;
      if (response.status === 201) {
        const result = await response.json();
        if (uploadController !== controller || pageInactive) return;
        if (!isConfirmationPath(result.redirect_url)) throw saveError(retryMessage);
        discardPhotos(photos); window.location.assign(result.redirect_url); return;
      }
      if (response.redirected) {
        const destination = new URL(response.url);
        if (destination.origin !== new URL(form.action).origin || !isConfirmationPath(destination.pathname)) {
          throw saveError(destination.pathname.startsWith('/accounts/')
            ? 'Please sign in again before saving. Keep this page open so you do not lose your photos.' : retryMessage);
        }
        discardPhotos(photos); window.location.assign(response.url); return;
      }
      if (response.status === 200) {
        const documentResult = new DOMParser().parseFromString(await response.text(), 'text/html');
        const errors = [...documentResult.querySelectorAll('.errorlist')].map(e => e.textContent.trim());
        throw saveError(errors.length ? errors.join(' ') + ' Your photos are still here. Please check the details and try again.' : retryMessage);
      }
      throw saveError(response.status === 403
        ? 'We could not save this visit. Your sign-in or access may have expired. Keep this page open and ask your administrator for help.' : retryMessage);
    } catch (error) {
      if (uploadController === controller && !pageInactive) showSaveStatus(error.userMessage || retryMessage);
    }
    finally {
      clearTimeout(timeout);
      if (uploadController === controller) {
        uploadController = null;
        saving = false;
        consent.disabled = false;
        updateCameraControls();
        submit.textContent = 'Save patient visit';
      }
    }
  });
  consent.addEventListener('change', () => {
    if (consent.checked || saving) return;
    closeCamera();
    discardPhotos(photos);
    updatePhotoCount();
    status.textContent += ' Patient consent is required before opening the camera.';
  });
  window.addEventListener('pagehide', () => {
    pageInactive = true;
    uploadController?.abort();
    uploadController = null;
    saving = false;
    consent.disabled = false;
    closeCamera();
    discardPhotos(photos);
    submit.textContent = 'Save patient visit';
    updatePhotoCount();
  });
  window.addEventListener('pageshow', () => { pageInactive = false; updateCameraControls(); });
  document.addEventListener('visibilitychange', () => { if (document.hidden && camera) cancelCamera(); });
  updatePhotoCount();
  updateCameraControls();
})();
