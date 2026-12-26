const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const source = fs.readFileSync('static/users/comparison.js', 'utf8');

function element(properties = {}) {
  return Object.defineProperties({
    style: {},
    handlers: {},
    addEventListener(name, callback) { this.handlers[name] = callback; },
    emit(name) { this.handlers[name](); },
  }, Object.getOwnPropertyDescriptors(properties));
}

function figure() {
  const image = element();
  const canvas = element({style: {width: '100%'}});
  const stage = element({
    scrollLeft: 0, scrollTop: 0, clientWidth: 300, clientHeight: 300,
    get scrollWidth() { return 3 * parseFloat(canvas.style.width); },
    get scrollHeight() { return this.scrollWidth; },
  });
  const left = element({dataset: {rotation: '-90'}});
  const right = element({dataset: {rotation: '90'}});
  const minus = element();
  const plus = element();
  const output = element({textContent: '100%'});
  const controls = element({
    hidden: true,
    querySelector: selector => ({
      '[data-zoom="-0.5"]': minus, '[data-zoom="0.5"]': plus, output,
    })[selector],
    querySelectorAll: () => [left, right],
  });
  return {
    image, canvas, stage, left, right, minus, plus, output, controls,
    querySelector: selector => ({
      img: image, '.comparison-image': stage, '.comparison-image-canvas': canvas,
      '.comparison-controls': controls,
    })[selector],
  };
}

test('one photo per visit, two total, with deselection and restored selections', () => {
  const first = element({checked: true});
  const retake = element({checked: false});
  const previous = element({checked: false});
  const older = element({checked: false});
  const submit = element();
  const form = element({
    querySelector: () => submit,
    querySelectorAll: () => [[first, retake], [previous], [older]].map(photos => ({
      querySelectorAll: () => photos,
    })),
  });
  const window = element();
  vm.runInNewContext(source, {window, document: {
    querySelector: selector => selector === '[data-comparison-selection]' ? form : null,
    querySelectorAll: () => [],
  }});
  assert.equal(retake.disabled, true);
  assert.equal(previous.disabled, false);
  assert.equal(submit.disabled, true);
  previous.checked = true;
  form.emit('change');
  assert.equal(older.disabled, true);
  assert.equal(submit.disabled, false);
  first.checked = false;
  form.emit('change');
  assert.equal(retake.disabled, false);
  assert.equal(older.disabled, false);
  assert.equal(submit.disabled, true);
  older.checked = true;
  window.emit('pageshow');
  assert.equal(first.disabled, true);
  assert.equal(submit.disabled, false);
});

test('each compared photo has independent zoom and rotation', () => {
  const first = figure(), second = figure();
  vm.runInNewContext(source, {document: {
    querySelector: () => null, querySelectorAll: () => [first, second],
  }});
  assert.equal(first.controls.hidden, false);
  assert.equal(first.minus.disabled, true);
  first.plus.emit('click');
  first.right.emit('click');
  assert.equal(first.output.textContent, '150%');
  assert.equal(first.stage.scrollLeft, 75);
  assert.equal(first.image.style.transform, 'rotate(90deg)');
  assert.equal(second.output.textContent, '100%');
  assert.equal(second.image.style.transform, undefined);
  first.minus.emit('click');
  assert.equal(first.canvas.style.width, '100%');
  assert.equal(first.minus.disabled, true);
});

test('older thumbnails start loading only when the panel opens', () => {
  const image = element({
    dataset: {thumbnail: '/photos/synthetic/thumbnail/'},
    removeAttribute() { delete this.dataset.thumbnail; },
  });
  const history = element({
    open: false,
    querySelectorAll: () => image.dataset.thumbnail ? [image] : [],
  });
  vm.runInNewContext(source, {document: {
    querySelector: selector => selector === '.comparison-history' ? history : null,
    querySelectorAll: () => [],
  }});
  assert.equal(image.src, undefined);
  history.open = true;
  history.emit('toggle');
  assert.equal(image.src, '/photos/synthetic/thumbnail/');
  assert.equal(image.dataset.thumbnail, undefined);
});
