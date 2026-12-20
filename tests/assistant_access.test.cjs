const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('static/users/assistant_access.js', 'utf8');

function checkbox(name, checked = false) {
  const listeners = new Map();
  return {
    type: 'checkbox', name, checked,
    addEventListener(event, callback) { listeners.set(event, callback); },
    change(value) { this.checked = value; listeners.get('change')?.(); },
  };
}

test('bulk selection affects only its own displayed access group', () => {
  const first = checkbox('members');
  const second = checkbox('members', true);
  const invitation = checkbox('invitations');
  const memberToggle = checkbox('');
  const invitationToggle = checkbox('');
  const emptyToggle = checkbox('');
  const elements = [first, second, invitation, memberToggle, invitationToggle, emptyToggle];
  const toggles = [memberToggle, invitationToggle, emptyToggle];
  ['members', 'invitations', 'grants'].forEach((name, index) => {
    toggles[index].dataset = {selectAccess: name};
    toggles[index].form = {elements};
  });
  vm.runInNewContext(source, {document: {querySelectorAll: () => toggles}});
  assert.equal(memberToggle.indeterminate, true);
  assert.equal(emptyToggle.disabled, true);
  memberToggle.change(true);
  assert.equal(first.checked, true);
  assert.equal(second.checked, true);
  assert.equal(invitation.checked, false);
  first.change(false);
  assert.equal(memberToggle.indeterminate, true);
  invitationToggle.change(true);
  assert.equal(invitation.checked, true);
  memberToggle.change(false);
  assert.equal(second.checked, false);
  assert.equal(invitation.checked, true);
});
