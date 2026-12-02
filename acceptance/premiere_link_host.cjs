'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { setTimeout: wait } = require('node:timers/promises');
const vm = require('node:vm');

const [compiled, fixture] = process.argv.slice(2);
const panel = path.resolve(compiled, 'panel.js');

class Element {
  value = '';
  disabled = false;
  children = [];
  handlers = {};
  set textContent(value) {
    this.text = value;
    if (this.children.length) this.value = '';
    this.children = [];
  }
  get textContent() { return this.text || ''; }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  appendChild(option) {
    if (!this.children.length) this.value = option.value;
    this.children.push(option);
  }
}

async function main() {
  // Credentials arrive over stdin so process inspection cannot reveal them.
  const { origin, token, replacement, expectedMedia } = JSON.parse(
    await new Promise(resolve => {
      let buffer = '';
      process.stdin.setEncoding('utf8').on('data', data => { buffer += data; });
      process.stdin.on('end', () => resolve(buffer));
    })
  );
  const ids = ['workspaceOrigin', 'workspaceCode', 'librarySearch', 'linkedVideos', 'linkWorkspace',
    'unlinkWorkspace', 'findVideos', 'insertVideo', 'replaceVideo', 'linkedStatus'];
  const elements = Object.fromEntries(ids.map(id => [id, new Element()]));
  elements.workspaceOrigin.value = origin;
  elements.workspaceCode.value = token;
  const sequence = { guid: 'sequence-id', getPlayerPosition: async () => ({seconds: 2.5}) };
  const bin = { name: 'Selected bin' };
  const media = [];
  const actions = [];
  const project = {
    guid: 'project-id',
    getActiveSequence: async () => sequence,
    getInsertionBin: async () => bin,
    async importFiles(files, suppressUI, target, asNumberedStills) {
      assert.equal(suppressUI, true);
      assert.equal(target, bin);
      assert.equal(asNumberedStills, false);
      assert.equal(files.length, 1);
      assert.deepEqual(await fs.readFile(files[0]), await fs.readFile(expectedMedia));
      media.push({ name: path.basename(files[0], '.mp4'), mediaPath: files[0] });
      return true;
    },
    lockedAccess(callback) { callback(); },
    executeTransaction(callback, title) {
      assert.equal(title, 'Insert CuePorch video');
      callback({ addAction(action) { actions.push(action); } });
      return true;
    },
  };
  const binary = Symbol('binary');
  const modules = {
    premierepro: {
      Project: { getActiveProject: async () => project },
      FolderItem: { cast(item) { assert.equal(item, bin); return {getItems: async () => media}; } },
      ClipProjectItem: { cast(item) { return {getMediaFilePath: async () => item.mediaPath}; } },
      SequenceEditor: { getEditor(item) {
        assert.equal(item, sequence);
        return { createInsertProjectItemAction(...args) { return args; } };
      } },
    },
    uxp: { storage: { formats: { binary }, localFileSystem: {
      async getFolder() {
        return { async createFile(name, options) {
          assert.match(name, /^Private rehearsal - .+\.mp4$/);
          assert.equal(options.overwrite, false);
          const nativePath = path.join(fixture, name);
          return { name, nativePath, async write(data, options) {
            assert.equal(options.format, binary);
            await fs.writeFile(nativePath, Buffer.from(data), {flag: 'wx'});
          } };
        } };
      },
      async getFileForOpening() {
        return {name: path.basename(replacement), async getMetadata() { return fs.stat(replacement); },
          async read(options) {
            assert.equal(options.format, binary);
            const data = await fs.readFile(replacement);
            return Uint8Array.from(data).buffer;
          } };
      },
    } } },
  };
  const context = vm.createContext({
    console, URL, Blob, FormData, fetch,
    document: {
      readyState: 'interactive',
      getElementById: id => elements[id],
      createElement: () => new Element(),
    },
  });
  const cache = new Map();
  async function load(filename) {
    const module = { exports: {} };
    cache.set(filename, module.exports);
    const source = await fs.readFile(filename, 'utf8');
    const evaluate = vm.runInContext('(function (require, exports) {' + source + '\n})', context, { filename });
    evaluate(name => modules[name] || cache.get(path.resolve(compiled, name)), module.exports);
  }
  for (const name of ['markers.js', 'apply.js', 'linked-library.js', 'panel.js']) {
    await load(path.resolve(compiled, name));
  }
  async function click(id) {
    const button = elements[id];
    assert.equal(button.disabled, false);
    button.handlers.click();
    for (let attempt = 0; elements.linkWorkspace.disabled && attempt < 1200; attempt++) await wait(10);
    assert.equal(elements.linkWorkspace.disabled, false);
  }
  await click('linkWorkspace');
  assert.equal(elements.workspaceCode.value, '');
  assert.equal(elements.linkedStatus.textContent, 'Choose a video.');
  const [selected] = elements.linkedVideos.children;
  assert.equal(elements.linkedVideos.children.length, 1);
  assert.equal(selected.textContent, 'Private rehearsal');
  await click('insertVideo');
  assert.equal(elements.linkedStatus.textContent, 'Library video inserted at the playhead.');
  assert.deepEqual(actions, [[media[0], {seconds: 2.5}, 0, 0, true]]);
  await click('replaceVideo');
  assert.equal(elements.linkedStatus.textContent, 'Replacement saved as a new Library version.');
  await click('unlinkWorkspace');
  assert.equal(elements.linkedStatus.textContent, 'Workspace unlinked.');
}

main().catch(error => {
  process.stderr.write(String(error.stack || error));
  process.exitCode = 1;
});
