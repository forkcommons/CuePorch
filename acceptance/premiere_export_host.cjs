'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const { setTimeout: wait } = require('node:timers/promises');
const vm = require('node:vm');

const [compiled, source, output] = process.argv.slice(2).map(value => path.resolve(value));
const panel = path.join(compiled, 'panel.js');
const sequence = { name: 'Concert / final' };
const preset = { isFile: true, nativePath: path.join(compiled, 'MP4.epr') };
const button = {
  disabled: false,
  addEventListener(type, callback) {
    assert.equal(type, 'click');
    this.click = callback;
  },
};
const status = { textContent: '' };
let currentPreset = null;
let extension = 'mp4';
let renderSucceeds = false;
let lastOutput;

const folder = {
  nativePath: output,
  async getEntry(name) {
    const file = path.join(output, name);
    await fs.access(file);
    return { isFile: true, path: file, getMetadata: () => fs.stat(file) };
  },
  async renameEntry(file, name, options) {
    assert.deepEqual({ ...options }, { overwrite: false });
    assert.equal(path.basename(file.path), '.' + name);
    const target = path.join(output, name);
    await assert.rejects(fs.access(target), { code: 'ENOENT' });
    await fs.rename(file.path, target);
  },
};

const host = {
  Constants: { ExportType: { IMMEDIATELY: 2 } },
  Project: { async getActiveProject() { return { async getActiveSequence() { return sequence; } }; } },
  EncoderManager: {
    async getExportFileExtension(active, file) {
      assert.equal(active, sequence);
      assert.equal(file, preset.nativePath);
      return extension;
    },
    getManager() {
      return {
        async exportSequence(active, mode, result, file, full) {
          assert.equal(active, sequence);
          assert.equal(mode, host.Constants.ExportType.IMMEDIATELY);
          assert.equal(file, preset.nativePath);
          assert.equal(full, true);
          assert.equal(path.dirname(result), output);
          assert.match(path.basename(result), /^\.Concert final - .+\.mp4$/);
          assert.equal(button.disabled, true);
          lastOutput = result;
          if (!renderSucceeds) {
            await fs.writeFile(result, 'cancelled render');
            return false;
          }
          await fs.copyFile(source, result, 1);
          return true;
        },
      };
    },
  },
};

async function run() {
  const names = { exportSequence: button, exportStatus: status };
  const modules = {
    premierepro: host,
    uxp: {
      storage: { localFileSystem: {
        async getFileForOpening(options) {
          assert.deepEqual(Array.from(options.types), ['epr']);
          return currentPreset;
        },
        async getFolder() { return folder; },
      } },
    },
  };
  vm.runInNewContext(await fs.readFile(panel, 'utf8'), {
    require(name) { return modules[name] || require(path.join(compiled, name)); },
    document: { readyState: 'interactive', getElementById: name => names[name] },
  }, { filename: panel });

  async function click() {
    button.click();
    for (let attempt = 0; button.disabled && attempt < 300; attempt++) await wait(5);
    assert.equal(button.disabled, false);
  }

  await click();
  assert.equal(status.textContent, 'Export cancelled.');
  assert.equal(lastOutput, undefined);
  currentPreset = preset;
  extension = 'mov';
  await click();
  assert.match(status.textContent, /preset that produces MP4/);
  assert.equal(lastOutput, undefined);

  extension = 'MP4';
  await click();
  assert.match(status.textContent, /did not complete/);
  assert.equal(await fs.readFile(lastOutput, 'utf8'), 'cancelled render');

  renderSucceeds = true;
  await click();
  assert.match(status.textContent, /^Saved Concert final - .+\.mp4 for CuePorch\./);
  const result = path.join(output, path.basename(lastOutput).slice(1));
  await assert.rejects(fs.access(lastOutput), { code: 'ENOENT' });
  assert.deepEqual(await fs.readFile(result), await fs.readFile(source));
  process.stdout.write(path.basename(result));
}

run().catch(error => {
  process.stderr.write(String(error.stack || error));
  process.exitCode = 1;
});
