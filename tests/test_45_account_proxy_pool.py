from __future__ import annotations

import subprocess
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]


def test_account_proxy_pool_ui_markers_present():
    html_src = (ROOT_DIR / "app_ui.py").read_text(encoding="utf-8")
    assert "Proxy Pool theo Cụm Danh Tính" in html_src
    assert "apAssignAccountProxy(acc, $event.target.value)" in html_src
    assert "apAutoAssignProxies" in html_src
    assert "apImportStudioProxies()" in html_src
    assert "apAccountProxyLabel(acc)" in html_src


def test_autopub_mixin_proxy_methods_via_node():
    mixin_path = (ROOT_DIR / "static" / "js" / "autopub_mixin.js").as_posix()
    node_script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync('{mixin_path}', 'utf8');
const sandbox = {{
  window: {{ confirm: () => false }},
  console,
  localStorage: {{ getItem: () => '', setItem: () => {{}} }}
}};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);
const mixin = sandbox.window.AutopubMixin;

async function run() {{
  const calls = [];
  const notes = [];
  const ctx = {{
    ...mixin.methods,
    notify: (msg, kind) => notes.push({{ msg, kind }}),
    apAccountDisplayName: (a) => a.accountName || a.id,
    apFetch: async (path, opts) => {{
      if (path === '/social-accounts') return [{{ id: 'th1', platform: 'THREADS', accountName: 'tyty', proxyMode: 'DIRECT' }}];
      if (path === '/proxies') return [{{ id: 'prx1', label: 'VN-01', country: 'VN', isActive: true, maxAccountsPerPlatform: 2, usageByPlatform: {{ THREADS: 1 }} }}];
      calls.push({{ path, method: opts?.method || 'GET', body: opts?.body ? JSON.parse(opts.body) : null }});
      return {{ assignedCount: 2, unassignedCount: 0 }};
    }},
    autopub: mixin.data().autopub
  }};

  // 1. Check label formatting across Direct / Active / Disabled proxies
  if (ctx.apAccountProxyLabel({{ proxyMode: 'DIRECT' }}) !== '🌐 Direct') {{
    throw new Error('Expected Direct label');
  }}
  if (ctx.apAccountProxyLabel({{ proxyMode: 'PROXY_ALL', proxy: {{ label: 'VN-01', country: 'VN', isActive: true }} }}) !== '🛡️ VN-01 · VN') {{
    throw new Error('Expected active proxy label');
  }}
  if (!ctx.apAccountProxyLabel({{ proxyMode: 'PROXY_ALL', proxy: {{ label: 'VN-01', isActive: false }} }}).includes('⚠️')) {{
    throw new Error('Expected disabled proxy warning badge');
  }}

  // 2. Check apAssignAccountProxy sets PROXY_ALL when proxyId given and DIRECT when cleared
  await ctx.apAssignAccountProxy({{ id: 'th1', accountName: 'tyty', platform: 'THREADS' }}, 'prx1');
  if (calls[0].path !== '/social-accounts/th1/proxy' || calls[0].body.proxyMode !== 'PROXY_ALL' || calls[0].body.proxyId !== 'prx1') {{
    throw new Error('Unexpected proxy assign payload: ' + JSON.stringify(calls[0]));
  }}

  await ctx.apAssignAccountProxy({{ id: 'th1', accountName: 'tyty', platform: 'THREADS' }}, '');
  if (calls[1].body.proxyMode !== 'DIRECT' || calls[1].body.proxyId !== null) {{
    throw new Error('Unexpected unassign payload: ' + JSON.stringify(calls[1]));
  }}

  // 3. Check apAutoAssignProxies sends cluster platforms
  await ctx.apAutoAssignProxies(['THREADS', 'FACEBOOK', 'TIKTOK', 'YOUTUBE']);
  if (!calls.some(c => c.path === '/proxies/auto-assign' && c.body.platforms.length === 4)) {{
    throw new Error('Expected auto-assign call with 4 platforms');
  }}

  console.log('AUTOPUB_PROXY_MIXIN_OK');
}}
run().catch(e => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node failed: {proc.stdout}\n{proc.stderr}"
    assert "AUTOPUB_PROXY_MIXIN_OK" in proc.stdout
