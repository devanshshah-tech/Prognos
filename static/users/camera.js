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
    confirm.disabled = !ready || !taken || camera.capturing;
    torch.disabled = !ready || !camera.torchAvailable || camera.controlPending || camera.capturing;
    torch.textContent = !ready || camera.torchAvailable
      ? (camera?.torchOn ? 'Flashlight on' : 'Flashlight off') : 'Flashlight unavailable';
    torch.setAttribute('aria-pressed', String(!!camera?.torchOn));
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

  function closeCamera(message) {
    const current = camera;
    camera = null;
    touches.clear();
    pinch = null;
    if (current) {
      current.stream?.getTracks().forEach(track => track.stop());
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

  async function applyCameraControls(current) {
    if (current.controlPending || !current.track) return;
    current.controlPending = true;
    updateCameraControls();
    try {
      while (camera === current) {
        const zoom = current.zoom;
        const torchOn = current.torchOn;
        const zoomChanged = current.hardwareZoom && zoom !== current.appliedZoom;
        const torchChanged = current.torchAvailable && torchOn !== current.appliedTorch;
        if (!zoomChanged && !torchChanged) break;
        const advanced = [];
        if (current.hardwareZoom) advanced.push({zoom});
        if (current.torchAvailable) advanced.push({torch:torchOn});
        try {
          await current.track.applyConstraints({...current.baseConstraints, advanced});
        } catch (error) {
          if (camera !== current) return;
          if (zoomChanged) useDigitalZoom(current, zoom, current.appliedZoom);
          current.torchOn = current.appliedTorch;
          if (torchChanged) dialogStatus.textContent = 'Unable to change the flashlight on this device.';
          break;
        }
        if (camera !== current) return;
        current.appliedTorch = torchOn;
        if (current.hardwareZoom) {
          const actual = current.track.getSettings?.().zoom;
          current.appliedZoom = zoom;
          if (Number.isFinite(actual) && Math.abs(actual - zoom) > current.hardwareZoom.step / 2 && current.zoom === zoom) {
            useDigitalZoom(current, zoom, actual);
          }
        }
      }
    } finally {
      current.controlPending = false;
      if (camera === current) updateCameraControls();
    }
  }

  function setZoom(value) {
    const current = camera;
    if (!current?.ready || current.capturing) return;
    current.zoom = clampZoom(value, zoomRange(current));
    if (current.hardwareZoom) applyCameraControls(current);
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
    if (!camera?.ready || !camera.torchAvailable || camera.controlPending) return;
    camera.torchOn = !camera.torchOn;
    applyCameraControls(camera);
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
    const current = {stream:null, ready:false, staged:[], capturing:false, controlPending:false,
      zoom:1, digitalZoom:1, appliedZoom:1, hardwareZoom:null, torchAvailable:false, torchOn:false, appliedTorch:false};
    camera = current;
    dialogStatus.textContent = 'Opening camera...';
    updateCameraControls();
    try {
      dialog.showModal();
      const base = {facingMode:{ideal:'environment'},width:{ideal:2048},height:{ideal:1536}};
      const requestZoom = navigator.mediaDevices.getSupportedConstraints?.().zoom === true;
      let stream;
      try {
        stream = await navigator.mediaDevices.getUserMedia({audio:false,video:{...base,...(requestZoom ? {zoom:true} : {})}});
      } catch (error) {
        if (!requestZoom || camera !== current || !consent.checked) throw error;
        let basePermissionGranted = false;
        if (error.name === 'NotAllowedError') {
          try { basePermissionGranted = (await navigator.permissions?.query({name:'camera'}))?.state === 'granted'; }
          catch (permissionError) { /* Keep the browser's camera permission decision. */ }
        }
        if (camera !== current || !consent.checked || (!basePermissionGranted && !['TypeError', 'OverconstrainedError'].includes(error.name))) throw error;
        stream = await navigator.mediaDevices.getUserMedia({audio:false,video:base});
      }
      if (camera !== current || pageInactive || document.hidden || !consent.checked) {
        stream.getTracks().forEach(track => track.stop());
        if (camera === current) closeCamera();
        return;
      }
      current.stream = stream;
      current.track = stream.getVideoTracks?.()[0] || stream.getTracks()[0];
      video.srcObject = stream;
      await video.play();
      if (camera !== current) return;
      let capabilities = {};
      try { capabilities = current.track.getCapabilities?.() || {}; } catch (error) { /* Digital zoom remains available. */ }
      const range = capabilities.zoom;
      if (current.track.applyConstraints && Number.isFinite(range?.min) && range.min > 0 && Number.isFinite(range?.max) && range.max > range.min) {
        current.hardwareZoom = {min:range.min, max:range.max, step:Number.isFinite(range.step) && range.step > 0 ? range.step : 0.1};
        current.zoom = current.appliedZoom = clampZoom(current.track.getSettings?.().zoom || 1, current.hardwareZoom);
      }
      current.torchAvailable = !!current.track.applyConstraints &&
        (capabilities.torch === true || (Array.isArray(capabilities.torch) && capabilities.torch.includes(true) && capabilities.torch.includes(false)));
      current.torchOn = current.appliedTorch = current.torchAvailable && current.track.getSettings?.().torch === true;
      const {zoom, torch: previousTorch, advanced, ...baseConstraints} = current.track.getConstraints?.() || {};
      current.baseConstraints = baseConstraints;
      current.track.addEventListener?.('ended', () => {
        if (camera === current) closeCamera('Camera disconnected. Unconfirmed photographs were discarded.');
      });
      current.ready = true;
      dialogStatus.textContent = 'Pinch to zoom. Tap the shutter to take a photograph.';
      updateCameraControls();
      resizeFrame();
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
    if (!camera?.ready || camera.capturing || !camera.staged.length || !consent.checked) return;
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
