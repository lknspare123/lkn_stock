/* Per-item transfer history (items sent to other branches) — shared by the Items page and the Main-stock page.
   Usage: TransferHistory.mount(containerElement, {id, code, kh}) */
(function () {
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const money = n => '$' + (Number(n) || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const qty = n => { n = Number(n || 0); return Number.isInteger(n) ? n.toLocaleString('en-US') : n.toLocaleString('en-US', {maximumFractionDigits: 2}); };
  const dmy = d => /^\d{4}-\d\d-\d\d/.test(d || '') ? d.slice(8, 10) + '/' + d.slice(5, 7) + '/' + d.slice(0, 4) : (d || '–');

  function mount(box, item) {
    box.innerHTML =
      '<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;margin-bottom:10px">' +
      '<div><label>ចាប់ពីថ្ងៃ</label><input type="date" class="th-s"></div>' +
      '<div><label>ដល់ថ្ងៃ</label><input type="date" class="th-e"></div>' +
      '<div><label>សាខា</label><select class="th-b"><option value="">ទាំងអស់</option></select></div>' +
      '<button type="button" class="btn sec sm th-clear">✖ សម្អាតតម្រង</button>' +
      '<button type="button" class="btn sec sm th-csv">⬇ CSV</button></div>' +
      '<div class="th-sum" style="margin-bottom:10px"></div>' +
      '<div class="tw short"><table><thead><tr><th>កាលបរិច្ឆេទ</th><th>លេខប័ណ្ណផ្ទេរ</th><th>សាខាគោលដៅ</th><th>អ្នកដឹកជញ្ជូន</th>' +
      '<th class="num">បរិមាណ</th><th class="num">ថ្លៃដើម/ឯកតា</th><th class="num">សរុបថ្លៃដើម</th><th>សម្គាល់</th></tr></thead><tbody class="th-body"></tbody></table></div>';
    const q = s => box.querySelector(s), body = q('.th-body'), sum = q('.th-sum'), selB = q('.th-b');
    let rows = [];

    const visible = () => rows.filter(r => !selB.value || r.branch === selB.value);

    function draw() {
      const v = visible();
      const total = v.reduce((a, r) => a + r.qty, 0), cost = v.reduce((a, r) => a + r.qty * r.cost, 0);
      const by = {}; v.forEach(r => { by[r.branch || '–'] = (by[r.branch || '–'] || 0) + r.qty; });
      sum.innerHTML = v.length
        ? `<b>វេរចេញសរុប: ${qty(total)}</b> · ${v.length} ដង · ថ្លៃដើមសរុប ${money(cost)}<br>` +
          Object.keys(by).sort().map(b => `<span class="pill ok" style="margin:3px 6px 0 0;display:inline-block">${esc(b)}: ${qty(by[b])}</span>`).join('')
        : '<span class="muted">មិនមានការផ្ទេរក្នុងលក្ខខណ្ឌនេះ</span>';
      body.innerHTML = v.map(r => `<tr><td>${dmy(r.date)}</td><td><a href="/transfers/${encodeURIComponent(r.code)}/print" target="_blank" rel="noopener">${esc(r.code)}</a></td>` +
        `<td>${esc(r.branch) || '–'}</td><td>${esc(r.driver) || '–'}</td><td class="num">${qty(r.qty)}</td><td class="num">${money(r.cost)}</td>` +
        `<td class="num">${money(r.qty * r.cost)}</td><td>${esc(r.remark) || '–'}</td></tr>`).join('') ||
        '<tr><td colspan="8" class="muted">មិនទាន់មានការផ្ទេរទៅសាខា</td></tr>';
    }

    async function load() {
      body.innerHTML = '<tr><td colspan="8" class="muted">កំពុងផ្ទុក…</td></tr>';
      const p = new URLSearchParams({start: q('.th-s').value, end: q('.th-e').value});
      try {
        const res = await fetch(`/api/items/${encodeURIComponent(item.id)}/transfers?${p}`);
        if (!res.ok) throw new Error(res.status);
        rows = await res.json();
      } catch (e) { rows = []; body.innerHTML = '<tr><td colspan="8" class="muted">មិនអាចផ្ទុកទិន្នន័យបានទេ</td></tr>'; sum.textContent = ''; return; }
      const keep = selB.value, names = [...new Set(rows.map(r => r.branch).filter(Boolean))].sort();
      selB.innerHTML = '<option value="">ទាំងអស់</option>' + names.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('');
      selB.value = names.includes(keep) ? keep : '';
      draw();
    }

    q('.th-s').addEventListener('change', load); q('.th-e').addEventListener('change', load);
    selB.addEventListener('change', draw);
    q('.th-clear').addEventListener('click', () => { q('.th-s').value = q('.th-e').value = ''; selB.value = ''; load(); });
    q('.th-csv').addEventListener('click', () => {
      const cell = v => '"' + String(v ?? '').replace(/"/g, '""') + '"';
      const lines = [['Date', 'Transfer', 'Branch', 'Driver', 'Qty', 'Unit cost', 'Total cost', 'Remark'].map(cell).join(',')]
        .concat(visible().map(r => [r.date, r.code, r.branch, r.driver, r.qty, r.cost.toFixed(2), (r.qty * r.cost).toFixed(2), r.remark].map(cell).join(',')));
      const a = document.createElement('a');
      a.href = URL.createObjectURL(new Blob(['\ufeff' + lines.join('\r\n')], {type: 'text/csv;charset=utf-8'}));
      a.download = 'transfers-' + String(item.code || 'item') + '.csv'; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 500);
    });
    load();
  }
  window.TransferHistory = {mount};
})();
