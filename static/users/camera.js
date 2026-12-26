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
  const photoFlash = document.getElementById('camera-photo-flash');
  const androidLightHelp = document.getElementById('camera-android-light-help');
  const flipCamera = document.getElementById('camera-flip');
  const zoomOut = document.getElementById('camera-zoom-out');
  const zoomIn = document.getElementById('camera-zoom-in');
  const zoomValue = document.getElementById('camera-zoom-value');
  const consent = document.getElementById('id_consent_confirmed');
  const status = document.getElementById('camera-status');
  const submitStatus = document.getElementById('submit-status');
  const submit = document.getElementById('submit-button');
  const previews = document.getElementById('photo-previews');
  const isAndroid = navigator.userAgentData?.platform === 'Android' || /Android/i.test(navigator.userAgent || '');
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
  const constraintTimeout = 1500;
  let camera = null;
  const photos = [];
  let saving = false;
  let uploadController = null;
  let pageInactive = false;
  const touches = new Map();
  let pinch = null;

  // Keep the browser's first camera choice for each direction during this page visit.
  const preferredCameraIds = {environment:'',user:''};

  function cameraConstraints(facing, exact = false) {
    const deviceId = preferredCameraIds[facing];
    return {facingMode:exact ? {exact:facing} : {ideal:facing},
      ...(deviceId ? {deviceId:{exact:deviceId}} : {})};
  }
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
    torch.disabled = !ready || !camera.torchCanTry || camera.controlPending || camera.capturing || camera.controlStalled;
    if (!ready) torch.textContent = 'Flashlight';
    else if (!camera.torchCanTry || (camera.controlStalled && !camera.torchAttempted)) torch.textContent = 'Flashlight unavailable';
    else if (camera.torchChanging) torch.textContent = camera.torchOn ? 'Turning on...' : 'Turning off...';
    else if (camera.appliedTorch === true) torch.textContent = 'Flashlight on';
    else if (camera.torchAttempted && camera.appliedTorch === null) torch.textContent = 'Flashlight unverified';
    else if (camera.torchAvailable && camera.appliedTorch === false) torch.textContent = 'Flashlight off';
    else torch.textContent = 'Try flashlight';
    torch.setAttribute('aria-pressed', camera?.torchAttempted && camera.appliedTorch === null
      ? 'mixed' : String(camera?.appliedTorch === true));
    const flashAvailable = ready && !!camera.photoCapture && camera.appliedTorch !== true;
    photoFlash.hidden = !flashAvailable;
    photoFlash.disabled = !flashAvailable || camera.capturing || camera.controlPending;
    photoFlash.setAttribute('aria-pressed', String(!!camera?.photoFlashEnabled));
    photoFlash.textContent = camera?.photoFlashEnabled ? 'Flash on capture: on' : 'Flash on capture: off';
    if (androidLightHelp) androidLightHelp.hidden = !(isAndroid && ready && camera.facing === 'environment');
    const flipLabel = camera?.facing === 'user' ? 'Switch to rear camera' : 'Switch to front camera';
    flipCamera.setAttribute('aria-label', flipLabel);
    flipCamera.setAttribute('title', flipLabel);
    flipCamera.disabled = !ready || camera.controlPending || camera.capturing || camera.switching;
    zoomOut.disabled = !ready || camera.capturing || zoom <= range.min;
    zoomIn.disabled = !ready || camera.capturing || zoom >= range.max;
    zoomValue.textContent = `${Number(zoom.toFixed(2))}\u00d7${ready && !camera.hardwareZoom ? ' digital' : ''}`;
    sessionCount.textContent = `${taken} taken \u00b7 ${photos.length + taken}/${maxPhotos}`;
    confirm.textContent = taken ? `\u2713 Add ${taken} ${taken === 1 ? 'photo' : 'photos'}` : '\u2713 Add photos';
    const scale = camera?.digitalZoom || 1;
    video.style.transform = camera?.facing === 'user' ? `scale(${-scale}, ${scale})` : `scale(${scale})`;
  }

  function frameAspect() {
    const aspect = video.videoWidth / video.videoHeight;
    return camera.portrait && aspect > 1 ? 1 / aspect : aspect;
  }

  function resizeFrame() {
    if (!camera || !video.videoWidth || !video.videoHeight) return;
    const area = stage.getBoundingClientRect();
    if (!area.width || !area.height) return;
    const aspect = frameAspect();
    const width = Math.min(area.width, area.height * aspect);
    frame.style.width = `${width}px`;
    frame.style.height = `${width / aspect}px`;
  }

  async function lockCameraOrientation(current) {
    const orientation = window.screen?.orientation;
    if (!orientation?.lock) return;
    try {
      if (!document.fullscreenElement && document.fullscreenEnabled) {
        await document.documentElement.requestFullscreen();
        if (camera !== current) {
          if (!camera && document.fullscreenElement === document.documentElement) {
            await document.exitFullscreen();
          }
          return;
        }
        current.fullscreen = true;
      }
      await orientation.lock(current.portrait ? 'portrait' : 'landscape');
      if (camera === current) current.orientationLocked = true;
      else if (!camera) orientation.unlock();
    } catch {
      // Some browsers deny fullscreen or orientation locking. Keep the opening crop.
    }
  }

  function releaseStream(current) {
    const stream = current.stream;
    current.stream = null;
    current.track = null;
    current.photoCapture = null;
    current.photoFlashEnabled = false;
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
    const requested = current.videoConstraints?.facingMode?.exact;
    return requested === 'environment' ? 'rear' : requested === 'user' ? 'front' : '';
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

  async function openStream(current, constraints, facing, requireDirection = false) {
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
    current.controlStalled = false;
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
      const direction = cameraDirection(trackSettings(current.track), current.capabilities, current.track.label);
      const actualFacing = direction === 'front' ? 'user' : direction === 'rear' ? 'environment' : facing;
      if (requireDirection && actualFacing !== facing) throw new Error('Requested camera direction unavailable');
      current.facing = actualFacing;
      current.deviceId = cameraDeviceId(current);
      if (current.deviceId) preferredCameraIds[actualFacing] = current.deviceId;
      await improveCaptureResolution(current);
      if (!cameraIsCurrent(current)) return false;
      return true;
    } catch (error) {
      if (camera === current) releaseStream(current);
      throw error;
    }
  }

  async function improveCaptureResolution(current) {
    const track = current.track;
    const settings = trackSettings(track);
    const {width, height} = settings;
    if (!track.applyConstraints || !width || !height || Math.max(width, height) >= 2048) return;
    const capabilities = current.capabilities;
    const scale = Math.min(2560 / Math.max(width, height),
      (capabilities.width?.max || 2560) / width, (capabilities.height?.max || 2560) / height);
    if (scale <= 1) return;
    // Upgrade the active stream after selecting the lens, preserving its native proportions.
    const constraints = {
      ...current.videoConstraints,
      ...(current.deviceId ? {deviceId:{exact:current.deviceId}} : {}),
      width:{min:width, ideal:Math.round(width * scale)},
      height:{min:height, ideal:Math.round(height * scale)},
      aspectRatio:{exact:settings.aspectRatio || width / height},
    };
    if (await applyTrackConstraints(current, constraints) && cameraIsCurrent(current) && current.track === track) {
      current.capabilities = await readStreamingCapabilities(current);
    }
  }

  async function openInitialCamera(current) {
    try {
      return await openStream(current, cameraConstraints('environment'), 'environment');
    } catch (error) {
      if (!cameraIsCurrent(current) || !preferredCameraIds.environment ||
          !['NotFoundError', 'OverconstrainedError'].includes(error.name)) throw error;
      preferredCameraIds.environment = '';
      return openStream(current, cameraConstraints('environment'), 'environment');
    }
  }

  function configureCamera(current) {
    const track = current.track;
    const capabilities = current.capabilities;
    const settings = trackSettings(track);
    const range = capabilities.zoom;
    current.hardwareZoom = null;
    current.photoCapture = null;
    current.photoFlashEnabled = false;
    current.photoFlashProbePending = false;
    current.zoom = current.digitalZoom = current.appliedZoom = 1;
    current.torchAvailable = !!track.applyConstraints && supportsTorch(capabilities);
    // A rear stream without a reported toggleable torch can still support pinch
    // through the preview crop, without issuing camera-control commands.
    if (!current.controlStalled && track.applyConstraints && (current.facing !== 'environment' || current.torchAvailable) &&
        Number.isFinite(settings.zoom) && settings.zoom > 0 && Number.isFinite(range?.min) && range.min > 0 && Number.isFinite(range?.max) && range.max > range.min) {
      current.hardwareZoom = {min:range.min, max:range.max, step:Number.isFinite(range.step) && range.step > 0 ? range.step : 0.1};
      current.zoom = current.appliedZoom = settings.zoom;
    }
    current.torchCanTry = !!track.applyConstraints && (current.torchAvailable || (currentDirection(current) !== 'front' &&
      (currentDirection(current) === 'rear' || settings.torch === true || navigator.mediaDevices.getSupportedConstraints?.().torch === true)));
    current.appliedTorch = current.torchCanTry && typeof settings.torch === 'boolean' ? settings.torch : null;
    current.torchOn = current.appliedTorch === true;
    current.torchPending = current.torchAttempted = current.torchChanging = false;
    let appliedConstraints = {};
    try { appliedConstraints = track.getConstraints?.() || {}; } catch (error) { /* Keep the requested video constraints. */ }
    const {zoom, torch: previousTorch, advanced, ...constraints} = {...current.videoConstraints,...appliedConstraints};
    // Preserve the browser-selected dimensions if a later control needs to reapply constraints.
    current.baseConstraints = {...constraints,
      ...(current.deviceId ? {deviceId:{exact:current.deviceId}} : {}),
      ...(settings.width > 0 ? {width:{ideal:settings.width}} : {}),
      ...(settings.height > 0 ? {height:{ideal:settings.height}} : {})};
    current.initialZoom = current.appliedZoom;
    track.addEventListener?.('ended', () => {
      if (camera === current && current.track === track) closeCamera('Camera disconnected. Unconfirmed photographs were discarded.');
    });
    current.ready = true;
    dialogStatus.textContent = current.torchCanTry && !current.torchAvailable
      ? 'Pinch to zoom. Flashlight support is unconfirmed on this camera.'
      : 'Pinch to zoom. Tap the shutter to take a photograph.';
    updateCameraControls();
    resizeFrame();
    discoverPhotoFlash(current);
  }

  function closeCamera(message) {
    const current = camera;
    camera = null;
    touches.clear();
    pinch = null;
    if (current) {
      if (current.orientationLocked) window.screen.orientation.unlock();
      if (current.fullscreen && document.fullscreenElement === document.documentElement) {
        document.exitFullscreen().catch(() => {});
      }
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

  async function withCameraDeadline(operation, milliseconds) {
    let timer;
    try {
      return await Promise.race([
        operation,
        new Promise((resolve, reject) => {
          timer = setTimeout(() => reject(new Error('Camera operation timed out')), milliseconds);
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  }

  async function discoverPhotoFlash(current) {
    if (current.facing !== 'environment' || current.photoCapture || current.photoFlashProbePending ||
        typeof window.ImageCapture !== 'function' || typeof window.createImageBitmap !== 'function') return;
    const track = current.track;
    current.photoFlashProbePending = true;
    try {
      const imageCapture = new window.ImageCapture(track);
      const capabilities = await withCameraDeadline(imageCapture.getPhotoCapabilities(), constraintTimeout);
      if (!cameraIsCurrent(current) || current.track !== track || !capabilities.fillLightMode?.includes('flash')) return;
      current.photoCapture = imageCapture;
      updateCameraControls();
    } catch (error) {
      // The continuous flashlight and normal shutter remain available.
    } finally {
      if (cameraIsCurrent(current) && current.track === track) current.photoFlashProbePending = false;
    }
  }

  async function applyTrackConstraints(current, constraints) {
    if (current.controlStalled) return false;
    let timer;
    try {
      return await Promise.race([
        current.track.applyConstraints(constraints).then(() => true, () => false),
        new Promise(resolve => {
          timer = setTimeout(() => {
            current.controlStalled = true;
            resolve(false);
          }, constraintTimeout);
        }),
      ]);
    } catch (error) {
      return false;
    } finally {
      clearTimeout(timer);
    }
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
    // Some Android camera drivers report torch support only after preview has run.
    current.capabilities = await readStreamingCapabilities(current);
    if (!cameraIsCurrent(current) || current.track !== track) return false;
    if (supportsTorch(current.capabilities)) current.torchAvailable = true;
    const before = {...trackSettings(track)};
    // Apply the light independently. Reapplying camera presets/zoom in this call can extinguish the light.
    const attempts = [
      {advanced:[{torch:target}]},
      {torch:{exact:target}},
      {torch:target},
      {...current.baseConstraints, torch:{exact:target}},
      {...current.baseConstraints, advanced:[{torch:target}]},
    ];
    let workingReducedResolution = null;
    const firstResolutionPreservingAttempt = 3;
    current.torchResolutionReduced = false;
    for (let i = 0; i < attempts.length; i++) {
      if (!cameraIsCurrent(current) || current.track !== track) return false;
      if (workingReducedResolution && i < firstResolutionPreservingAttempt) continue;
      if (!await applyTrackConstraints(current, attempts[i])) {
        if (current.controlStalled) return false;
        continue;
      }
      if (!cameraIsCurrent(current) || current.track !== track) return false;
      if (await verifyTorch(current, target)) {
        current.torchResolutionReduced = resolutionReduced(before, trackSettings(track));
        if (i === attempts.length - 1 || !current.torchResolutionReduced) return true;
        workingReducedResolution = attempts[i];
      }
    }
    if (!workingReducedResolution || !cameraIsCurrent(current) || current.track !== track) return false;
    // If maintaining the original resolution failed, restore the command that had actually enabled the light.
    if (!await applyTrackConstraints(current, workingReducedResolution)) return false;
    if (!cameraIsCurrent(current) || current.track !== track) return false;
    const verified = await verifyTorch(current, target);
    current.torchResolutionReduced = resolutionReduced(before, trackSettings(track));
    return verified;
  }

  async function applyHardwareZoom(current, zoom) {
    if (!await applyTrackConstraints(current, {...current.baseConstraints, advanced:[{zoom}]})) return null;
    const actual = trackSettings(current.track).zoom;
    return Number.isFinite(actual) && actual > 0 ? actual : null;
  }

  async function resetZoomForTorch(current) {
    const neutral = clampZoom(current.initialZoom, current.hardwareZoom);
    const actual = await applyHardwareZoom(current, neutral);
    if (!cameraIsCurrent(current)) return;
    current.appliedZoom = actual ?? current.appliedZoom;
    useDigitalZoom(current, current.zoom, current.appliedZoom);
  }

  async function applyCameraControls(current) {
    if (current.controlPending || !current.track) return;
    current.controlPending = true;
    updateCameraControls();
    try {
      while (cameraIsCurrent(current) && current.ready && current.track) {
        const zoom = current.zoom;
        const torchOn = current.torchOn;
        const zoomTolerance = (current.hardwareZoom?.step || 0) / 2 + 0.000001;
        const zoomChanged = current.hardwareZoom && Math.abs(zoom - current.appliedZoom) > zoomTolerance;
        const torchChanged = current.torchCanTry && current.torchPending;
        const restoreTorch = zoomChanged && current.torchCanTry && torchOn && current.appliedTorch === true;
        if (!zoomChanged && !torchChanged) break;
        if (zoomChanged) {
          const actual = await applyHardwareZoom(current, zoom);
          if (!cameraIsCurrent(current)) return;
          if (actual !== null) {
            current.appliedZoom = actual;
            if (current.zoom === zoom && Math.abs(actual - zoom) <= zoomTolerance) current.zoom = actual;
          }
          if (actual === null || Math.abs(actual - zoom) > zoomTolerance) {
            useDigitalZoom(current, current.zoom, current.appliedZoom);
            if (current.controlStalled) dialogStatus.textContent = 'Camera control timed out. Digital zoom is available. Reopen the camera to retry hardware controls.';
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
          if (!verified && !current.controlStalled && torchOn && current.hardwareZoom && Math.abs(current.appliedZoom - clampZoom(current.initialZoom, current.hardwareZoom)) > current.hardwareZoom.step / 2) {
            await resetZoomForTorch(current);
            if (!cameraIsCurrent(current)) return;
            verified = await requestTorch(current, torchOn);
            if (!cameraIsCurrent(current)) return;
          }
          if (!verified && torchOn && !current.controlStalled) {
            await discoverPhotoFlash(current);
            if (!cameraIsCurrent(current)) return;
          }
          current.torchChanging = false;
          current.torchAttempted = true;
          current.appliedTorch = verified ? torchOn : null;
          if (verified && torchOn) {
            current.torchAvailable = true;
            current.photoFlashEnabled = false;
          }
          const reportedZoom = trackSettings(current.track).zoom;
          if (current.hardwareZoom && Number.isFinite(reportedZoom) && reportedZoom > 0 &&
              Math.abs(reportedZoom - current.appliedZoom) > current.hardwareZoom.step / 2) {
            current.appliedZoom = reportedZoom;
            useDigitalZoom(current, current.zoom, reportedZoom);
          }
          if (current.controlStalled) {
            if (current.hardwareZoom) useDigitalZoom(current, current.zoom, current.appliedZoom);
            dialogStatus.textContent = 'Camera control timed out. Close the camera to release the flashlight, or take photos with digital zoom.';
          } else if (!verified) dialogStatus.textContent = torchOn
            ? (current.photoCapture
              ? 'Continuous flashlight unconfirmed. Try Flash on capture for the next photograph.'
              : 'Camera did not confirm the flashlight. Tap again to switch it off, then retry.')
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
    if (!camera?.ready || !camera.torchCanTry || camera.controlPending || camera.capturing || camera.controlStalled) return;
    // If an off request was unconfirmed, keep trying to turn the light off.
    camera.torchOn = camera.torchAttempted && camera.appliedTorch === null && !camera.torchOn ? false : !camera.torchOn;
    camera.torchPending = true;
    return applyCameraControls(camera);
  });

  photoFlash.addEventListener('click', () => {
    if (!camera?.ready || !camera.photoCapture || camera.controlPending || camera.capturing || camera.appliedTorch === true) return;
    camera.photoFlashEnabled = !camera.photoFlashEnabled;
    dialogStatus.textContent = camera.photoFlashEnabled
      ? 'Flash requested at the shutter. Review the captured framing and lighting.'
      : 'Flash on capture disabled.';
    updateCameraControls();
  });

  async function replaceCamera(current, facing) {
    const original = restoreConstraints(current);
    const originalFacing = current.facing;
    current.ready = false;
    current.switching = true;
    touches.clear();
    pinch = null;
    dialogStatus.textContent = 'Switching camera...';
    updateCameraControls();
    try {
      if (await openStream(current, cameraConstraints(facing, true), facing, true)) {
        configureCamera(current);
        return cameraIsCurrent(current) && current.ready;
      }
    } catch (error) {
      if (!cameraIsCurrent(current)) return false;
      try {
        if (await openStream(current, original, originalFacing, true)) {
          configureCamera(current);
          if (cameraIsCurrent(current)) dialogStatus.textContent = 'Unable to switch cameras. Previous camera restored.';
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

  flipCamera.addEventListener('click', async () => {
    const current = camera;
    if (!current?.ready || current.capturing || current.controlPending || current.switching) return;
    await replaceCamera(current, current.facing === 'user' ? 'environment' : 'user');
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
      switching:false, facing:'environment', capabilities:{}, zoom:1, digitalZoom:1, appliedZoom:1, hardwareZoom:null,
      torchAvailable:false, torchCanTry:false, torchOn:false, appliedTorch:null, torchPending:false, torchChanging:false, torchAttempted:false};
    const mobile = window.matchMedia?.('(pointer: coarse)').matches;
    current.portrait = mobile && window.matchMedia('(orientation: portrait)').matches;
    camera = current;
    dialogStatus.textContent = 'Opening camera...';
    updateCameraControls();
    try {
      dialog.showModal();
      if (mobile) lockCameraOrientation(current);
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
    const useFlash = current.photoFlashEnabled && !!current.photoCapture;
    let stillImage = null;
    try {
      const previewAspect = frameAspect();
      const zoom = current.digitalZoom;
      let source = video;
      let sourceWidth = video.videoWidth;
      let sourceHeight = video.videoHeight;
      if (useFlash) {
        dialogStatus.textContent = 'Capturing with flash...';
        const original = await withCameraDeadline(current.photoCapture.takePhoto({fillLightMode:'flash'}), 10000);
        if (!cameraIsCurrent(current)) return;
        const decoding = window.createImageBitmap(original, {imageOrientation:'from-image'});
        try {
          stillImage = await withCameraDeadline(decoding, 5000);
        } catch (error) {
          // A late decoder result after the deadline must also be released.
          decoding.then(bitmap => bitmap.close(), () => {});
          throw error;
        }
        if (!cameraIsCurrent(current)) return;
        source = stillImage;
        sourceWidth = stillImage.width;
        sourceHeight = stillImage.height;
      }
      const canvas = document.createElement('canvas');
      current.canvas = canvas;
      // Match the live view's aspect ratio and digital crop, including when the
      // camera's still-photo mode uses a different sensor aspect ratio.
      const width = Math.min(sourceWidth, sourceHeight * previewAspect) / zoom;
      const height = Math.min(sourceHeight, sourceWidth / previewAspect) / zoom;
      const ratio = Math.min(1, 2048 / Math.max(width, height));
      canvas.width = Math.max(1, Math.round(width * ratio));
      canvas.height = Math.max(1, Math.round(height * ratio));
      const context = canvas.getContext('2d');
      if (current.facing === 'user') context.setTransform(-1, 0, 0, 1, canvas.width, 0);
      context.drawImage(source, (sourceWidth-width)/2, (sourceHeight-height)/2,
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
      if (camera === current) {
        if (useFlash) {
          current.photoFlashEnabled = false;
          current.photoCapture = null;
          dialogStatus.textContent = 'Flash capture failed. Take a normal photograph, or reopen the camera to retry flash.';
        } else {
          dialogStatus.textContent = 'Capture failed. Please try again.';
        }
      }
    } finally {
      stillImage?.close();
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
