// Build an unsigned unpacked Windows desktop; assembly into a ZIP is separate.
for (const key of Object.keys(process.env)) {
  if (/^(?:WIN_)?CSC_/.test(key)) delete process.env[key];
}
process.env.CSC_IDENTITY_AUTO_DISCOVERY = 'false';
const { build, Platform, Arch } = require('electron-builder');
build({ targets: Platform.WINDOWS.createTarget('dir', Arch.x64), publish: 'never' })
  .catch(error => { console.error('Unsigned desktop build failed:', error.message); process.exitCode = 1; });
