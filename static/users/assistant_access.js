document.querySelectorAll('[data-select-access]').forEach(selectAll => {
    const boxes = Array.from(selectAll.form.elements).filter(element =>
        element.type === 'checkbox' && element.name === selectAll.dataset.selectAccess);
    function updateSelection() {
        const selected = boxes.filter(box => box.checked).length;
        selectAll.disabled = boxes.length === 0;
        selectAll.checked = boxes.length > 0 && selected === boxes.length;
        selectAll.indeterminate = selected > 0 && selected < boxes.length;
    }
    selectAll.addEventListener('change', () => {
        boxes.forEach(box => { box.checked = selectAll.checked; });
        updateSelection();
    });
    boxes.forEach(box => box.addEventListener('change', updateSelection));
    updateSelection();
});
