const selection = document.querySelector('[data-comparison-selection]');
if (selection) {
    const visits = Array.from(selection.querySelectorAll('.comparison-visit'), visit =>
        Array.from(visit.querySelectorAll('input[name="photos"]')));
    const submit = selection.querySelector('button[type="submit"]');
    const updateSelection = () => {
        const count = visits.flat().filter(photo => photo.checked).length;
        for (const photos of visits) {
            const occupied = photos.some(photo => photo.checked);
            for (const photo of photos) {
                photo.disabled = !photo.checked && (occupied || count >= 2);
            }
        }
        submit.disabled = count !== 2;
    };
    selection.addEventListener('change', updateSelection);
    window.addEventListener('pageshow', updateSelection);
    updateSelection();
}

const historyPanel = document.querySelector('.comparison-history');
if (historyPanel) {
    const loadHistory = () => {
        if (!historyPanel.open) return;
        for (const image of historyPanel.querySelectorAll('img[data-thumbnail]')) {
            image.src = image.dataset.thumbnail;
            image.removeAttribute('data-thumbnail');
        }
    };
    historyPanel.addEventListener('toggle', loadHistory);
    loadHistory();
}

for (const figure of document.querySelectorAll('[data-comparison-photo]')) {
    const image = figure.querySelector('img');
    const stage = figure.querySelector('.comparison-image');
    const canvas = figure.querySelector('.comparison-image-canvas');
    const controls = figure.querySelector('.comparison-controls');
    const minus = controls.querySelector('[data-zoom="-0.5"]');
    const plus = controls.querySelector('[data-zoom="0.5"]');
    const level = controls.querySelector('output');
    let rotation = 0;
    let zoom = 1;

    function changeZoom(step) {
        // Keep the same part of the image centered across zoom steps.
        const centerX = (stage.scrollLeft + stage.clientWidth / 2) / stage.scrollWidth;
        const centerY = (stage.scrollTop + stage.clientHeight / 2) / stage.scrollHeight;
        zoom = Math.max(1, Math.min(6, zoom + step));
        canvas.style.width = `${zoom * 100}%`;
        stage.scrollLeft = centerX * stage.scrollWidth - stage.clientWidth / 2;
        stage.scrollTop = centerY * stage.scrollHeight - stage.clientHeight / 2;
        level.textContent = `${zoom * 100}%`;
        minus.disabled = zoom === 1;
        plus.disabled = zoom === 6;
    }

    for (const button of controls.querySelectorAll('[data-rotation]')) {
        button.addEventListener('click', () => {
            rotation = (rotation + Number(button.dataset.rotation) + 360) % 360;
            image.style.transform = `rotate(${rotation}deg)`;
        });
    }
    minus.addEventListener('click', () => changeZoom(-0.5));
    plus.addEventListener('click', () => changeZoom(0.5));
    minus.disabled = true;
    controls.hidden = false;
}
