const $ = id => document.getElementById(id)
const panel = $('panel')
const dialog = $('editor')
let view = pageFromURL(), generation = 0, pending, editing, searchTimer, selectedJob

function pageFromURL() {
  return location.pathname.slice(1) || 'overview'
}

function navigate(page, job, pageNumber) {
  const path = page === 'overview' ? '/' : '/' + page
  if (location.pathname !== path) history.pushState(null, '', path)
  return load(page, job, false, pageNumber)
}

window.addEventListener('popstate', () => load(pageFromURL()))

function save(key, value) {
  try { localStorage.setItem('encoder.' + key, value) }
  catch { /* Continue in memory if browser storage is disabled. */ }
}
function toggle(id, enabled, glyph, label) {
  const button = $(id)
  button.title = label
  button.setAttribute('aria-label', label)
  button.setAttribute('aria-pressed', enabled)
  button.querySelector('use').setAttribute('href', '#' + glyph)
}
function theme(dark) {
  document.documentElement.classList.toggle('dark', dark)
  document.querySelector('meta[name="theme-color"]').content =
    getComputedStyle(document.documentElement).getPropertyValue('--paper').trim()
  toggle('theme', dark, dark ? 'sun' : 'moon', dark ? 'Use light mode' : 'Use dark mode')
}
$('theme').onclick = () => {
  const dark = !document.documentElement.classList.contains('dark')
  theme(dark)
  save('theme', dark ? 'dark' : 'light')
}
theme(document.documentElement.classList.contains('dark'))

function queueControls() {
  const menu = $('queue-menu')
  const selected = new Map()
  const rows = root => [...root.querySelectorAll('[data-queued]')]
  const ref = row => ({id:row.dataset.queued, added:Number(row.dataset.added)})
  let lastChecked, trigger, dragging, dropRow

  function render(root = panel) {
    const bar = root.querySelector('.selection')
    if (!bar) {
      selected.clear()
      lastChecked = null
      return
    }
    selected.delete(bar.dataset.active)
    const visible = rows(root)
    let checked = 0
    for (const row of visible) {
      const {id, added} = ref(row)
      if (selected.get(id)?.added !== added) selected.delete(id)
      const active = selected.has(id)
      row.querySelector('.select-job').checked = active
      row.classList.toggle('selected', active)
      if (active) checked++
    }
    const all = bar.querySelector('#select-page')
    all.checked = checked === visible.length
    all.indeterminate = checked > 0 && !all.checked
    bar.querySelector('#selection-count').textContent = selected.size ? selected.size + ' selected' : ''
    bar.querySelector('#clear-selection').hidden = bar.querySelector('#selection-actions').hidden = !selected.size
  }

  function select(row, checked) {
    const job = ref(row)
    if (checked) selected.set(job.id, job)
    else selected.delete(job.id)
  }

  function jobsFor(row) {
    if (!row || selected.has(row.dataset.queued)) return [...selected.values()]
    return [ref(row)]
  }

  function closeMenu() {
    if (!menu.hidden) queueMicrotask(flushRefresh)
    menu.hidden = true
    if (trigger?.getAttribute('aria-controls') === menu.id) trigger.removeAttribute('aria-expanded')
    trigger = null
    menu.replaceChildren()
  }

  function action(label, run, danger = false) {
    const item = document.createElement('button')
    item.textContent = label
    item.classList.toggle('danger', danger)
    item.onclick = () => {
      const target = trigger
      closeMenu()
      target.focus({preventScroll:true})
      run()
    }
    menu.append(item)
  }

  function queueActions(row) {
    const jobs = jobsFor(row)
    if (jobs.length > 1) {
      const count = document.createElement('small')
      count.textContent = jobs.length + ' selected'
      menu.append(count)
    } else if (row) {
      action('Edit job…', () => row.querySelector('[data-edit]').click())
    }
    for (const [move, label] of [['top','Move to top'], ['up','Move up'], ['down','Move down'], ['bottom','Move to bottom']]) {
      action(label, () => updateDashboard('/queue/move', {jobs, action:move}))
    }
    if (row) action('Remove from queue…', () => confirmRemoval(row, jobs), true)
  }

  function historyActions(job) {
    if (job.dataset.job) action('View details', () => job.click())
    if (masked) {
      action('Show filenames', () => $('privacy').click())
      return
    }
    action('Add back to queue…', () => retryJob(job))
    action('Delete from history…', () => confirmHistoryRemoval(job), true)
    if (job.dataset.newer) {
      action('Clear newer history…', () => confirmHistoryRemoval(job, 'after'), true)
    }
  }

  function quickActions() {
    if ($('add-folder')) action('Add videos…', () => $('add-folder').click())
    for (const link of document.querySelectorAll('nav [data-view]:not([aria-current])')) {
      action(link.textContent, () => navigate(link.dataset.view))
    }
    if (!masked && $('settings')) action('Settings…', () => $('settings').click())
    action(masked ? 'Show filenames' : 'Hide filenames', () => $('privacy').click())
    const dark = document.documentElement.classList.contains('dark')
    action(dark ? 'Use light theme' : 'Use dark theme', () => $('theme').click())
  }

  function openMenu(button, populate, x, y) {
    closeMenu()
    populate()
    trigger = button
    if (button.getAttribute('aria-controls') === menu.id) trigger.setAttribute('aria-expanded', 'true')
    const rect = button.getBoundingClientRect()
    menu.hidden = false
    menu.style.left = Math.max(8, Math.min(x ?? rect.left, innerWidth - menu.offsetWidth - 8)) + 'px'
    menu.style.top = Math.max(8, Math.min(y ?? rect.bottom, innerHeight - menu.offsetHeight - 8)) + 'px'
    menu.querySelector('button').focus({preventScroll:true})
  }

  panel.addEventListener('click', e => {
    const row = e.target.closest('[data-queued]')
    const button = e.target.closest('button')
    if (button?.matches('.grip, #queue-actions')) return openMenu(button, () => queueActions(row))
    if (button?.id === 'remove-selected') {
      if (!changingQueue) confirmRemoval(panel.querySelector('.row.selected'), jobsFor())
      return
    }
    if (button?.id === 'clear-selection') {
      selected.clear()
      lastChecked = null
    } else if (e.target.id === 'select-page') {
      for (const item of rows(panel)) select(item, e.target.checked)
      lastChecked = null
    } else if (row && e.target.matches('.select-job')) {
      const visible = rows(panel)
      const start = visible.findIndex(item => item.dataset.queued === lastChecked)
      const end = visible.indexOf(row)
      const range = e.shiftKey && start >= 0
        ? visible.slice(Math.min(start, end), Math.max(start, end) + 1) : [row]
      for (const item of range) select(item, e.target.checked)
      lastChecked = row.dataset.queued
    } else return
    render()
  })

  document.addEventListener('contextmenu', e => {
    if (e.shiftKey || e.target.closest('input, textarea, select, a, pre, dialog, [contenteditable]') ||
        !window.getSelection().isCollapsed || changingQueue) return
    e.preventDefault()
    if (menu.contains(e.target)) return
    const row = e.target.closest('[data-queued]')
    const job = e.target.closest('[data-history]')
    const waiting = e.target.closest('.row')?.querySelector('[data-edit]')
    const active = e.target.closest('.active-job, article[data-stage], #jobs [data-stage][data-job]')
    const show = (target, populate) => openMenu(target, populate, e.clientX || undefined, e.clientY || undefined)
    if (row) return show(row.querySelector('.grip'), () => queueActions(row))
    if (job) return show(job, () => historyActions(job))
    if (waiting) return show(waiting, () => {
      action('Edit job…', () => waiting.click())
      action('Remove from queue…', () => waiting.closest('.row').querySelector('[data-remove]').click(), true)
    })
    if (active) return show(active, () => {
      const log = active.querySelector('[data-job]') || active
      action(log.getAttribute('aria-expanded') === 'true' ? 'Hide log' : 'View log', () => log.click())
      for (const control of panel.querySelectorAll('.commands [data-action]')) {
        action(control.textContent.trim(), () => control.click(), control.classList.contains('stop'))
      }
    })
    show(e.target, quickActions)
  })

  menu.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      trigger.focus({preventScroll:true})
      closeMenu()
    } else if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
      e.preventDefault()
      const buttons = [...menu.querySelectorAll('button:not([hidden])')]
      const i = buttons.indexOf(document.activeElement) + (e.key === 'ArrowUp' ? -1 : 1)
      buttons[(i + buttons.length) % buttons.length].focus()
    }
  })
  for (const type of ['pointerdown','focusin']) {
    document.addEventListener(type, e => {
      if (!menu.hidden && !menu.contains(e.target)) closeMenu()
    })
  }
  window.addEventListener('resize', closeMenu)
  window.addEventListener('blur', closeMenu)
  panel.addEventListener('scroll', () => {
    if (!menu.hidden) closeMenu()
  }, true)

  function markDrop(row, side) {
    if (dropRow) delete dropRow.dataset.drop
    dropRow = row
    if (row) row.dataset.drop = side
  }

  function endDrag() {
    if (dragging) queueMicrotask(flushRefresh)
    dragging = null
    markDrop(null)
    for (const row of panel.querySelectorAll('.dragging')) row.classList.remove('dragging')
  }

  panel.addEventListener('dragstart', e => {
    const row = e.target.closest('[data-queued]')
    if (!row) return
    closeMenu()
    dragging = jobsFor(row)
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('text/plain', dragging.length + ' queued files')
    for (const item of rows(panel)) {
      if (item === row || (dragging.length > 1 && item.classList.contains('selected'))) {
        item.classList.add('dragging')
      }
    }
  })
  panel.addEventListener('dragover', e => {
    if (!dragging) return
    const row = e.target.closest('[data-queued]')
    if (!row || row.classList.contains('dragging')) return markDrop(null)
    e.preventDefault()
    const rect = row.getBoundingClientRect()
    markDrop(row, e.clientY < rect.top + rect.height / 2 ? 'before' : 'after')
  })
  panel.addEventListener('dragleave', e => {
    if (!panel.contains(e.relatedTarget)) markDrop(null)
  })
  panel.addEventListener('drop', e => {
    if (!dragging) return
    e.preventDefault()
    if (dropRow && dropRow.contains(e.target)) {
      updateDashboard('/queue/move', {jobs:dragging, action:dropRow.dataset.drop, anchor:ref(dropRow)})
    }
    endDrag()
  })
  panel.addEventListener('dragend', endDrag)

  function reset() {
    closeMenu()
    endDrag()
    selected.clear()
    lastChecked = null
  }
  function showMoved({jobs, action}) {
    const moved = new Set(jobs.map(job => job.id))
    const visible = rows(panel).filter(item => moved.has(item.dataset.queued))
    const last = action === 'bottom' || action === 'down'
    visible.at(last ? -1 : 0)?.scrollIntoView({block:'nearest'})
  }
  function forget(jobs) {
    for (const job of jobs) selected.delete(job.id)
  }
  return {render, reset, showMoved, forget, busy:() => dragging || !menu.hidden}
}

const queueOrder = queueControls()
let changingQueue = false
let masked = true
function privacy(hide, initial = false) {
  const page = document.querySelector('.history.inspecting') ? null : $('page')?.value
  masked = hide
  closeImport()
  closeSettings()
  closeRemoval()
  queueOrder.reset()
  if ($('settings')) $('settings').hidden = masked
  // Remove private text immediately, even if the replacement request fails.
  panel.replaceChildren()
  dialog.close()
  editing = null
  $('source-path').textContent = ''
  $('source').textContent = $('destination').value = $('invalid').textContent = ''
  $('status').textContent = $('notice').textContent = ''
  $('status').className = ''
  toggle('privacy', masked, masked ? 'hidden' : 'eye', masked ? 'Show filenames' : 'Hide filenames')
  if (!initial) load(view, selectedJob, false, page)
}
$('privacy').onclick = () => {
  save('masked', String(!masked))
  privacy(!masked)
}
window.addEventListener('storage', e => {
  if (e.key === null || e.key === 'encoder.masked') privacy(e.newValue !== 'false')
  if (e.key === 'encoder.theme') theme(e.newValue === 'dark')
})
window.addEventListener('pageshow', e => {
  if (e.persisted) {
    privacy(preference('masked', 'true') !== 'false', true)
    connectUpdates()
  }
})

async function dashboardFetch(url, options) {
  const response = await fetch(url, options)
  if (response.status === 401) {
    location.replace('/login?next=' + encodeURIComponent(location.pathname))
    throw new Error('Please sign in again.')
  }
  return response
}

async function load(page, job, refresh = false, pageNumber) {
  needsRefresh = false
  clearTimeout(searchTimer)
  const requestId = ++generation
  pending?.abort()
  pending = new AbortController()
  const params = new URLSearchParams({view: page, live: masked ? '0' : '1'})
  if (job) params.set('job', job)
  if (pageNumber) params.set('page', pageNumber)
  const updateHistory = pageNumber && page === 'history' && $('search')
  if (updateHistory) {
    params.set('q', $('search').value)
    params.set('outcome', $('filter').value)
  }
  if (page !== 'queue') queueOrder.reset()
  if (page !== 'detail') view = page
  selectedJob = job
  try {
    const result = await dashboardFetch('/panel?' + params, {signal: pending.signal, cache: 'no-store'})
    if (!result.ok) throw new Error()
    const html = await result.text()
    if (requestId !== generation) return
    if (refresh && (queueOrder.busy() || document.querySelector('dialog[open]'))) {
      needsRefresh = true
      return
    }
    $('notice').textContent = ''
    const fragment = document.createElement('template')
    fragment.innerHTML = html
    if (page === 'queue') queueOrder.render(fragment.content)
    const status = fragment.content.firstElementChild.dataset
    $('status').textContent = status.status
    $('status').className = status.online === '1' ? 'online' : 'online off'
    if (refresh) {
      // Trial lists grow during a search. Match them by ID and individual events by content.
      const detailKey = row => row.id || row.textContent
      const expanded = new Set([...panel.querySelectorAll('details[open]')].map(detailKey))
      if (expanded.size) {
        for (const row of fragment.content.querySelectorAll('details')) {
          if (expanded.has(detailKey(row))) row.open = true
        }
      }
      if (panel.firstElementChild?.isEqualNode(fragment.content.firstElementChild)) return
    }
    const focused = document.activeElement.id
    if (updateHistory) {
      // Keep the search box and filters mounted while updating the results.
      const scroll = $('jobs').scrollTop
      for (const id of ['history-heading', 'results', 'inspector']) {
        const next = fragment.content.querySelector('#' + id)
        if (!$(id).isEqualNode(next)) $(id).replaceWith(next)
      }
      if (refresh) $('jobs').scrollTop = scroll
    } else if (page === 'detail') {
      $('inspector').replaceWith(fragment.content.querySelector('#inspector'))
      document.querySelectorAll('#jobs button').forEach(b => {
        if (b.dataset.job === job) b.setAttribute('aria-current', 'true')
        else b.removeAttribute('aria-current')
      })
    } else {
      const focus = panel.contains(document.activeElement) ? document.activeElement.dataset : null
      const offsets = new Map()
      if (refresh) {
        for (const selector of ['[data-screen]', '[data-screen=overview] article', '#queue-list', '[data-screen=logs] .journal']) {
          const top = panel.querySelector(selector)?.scrollTop
          if (top) offsets.set(selector, top)
        }
      }
      panel.replaceChildren(fragment.content)
      for (const [selector, top] of offsets) panel.querySelector(selector)?.scrollTo(0, top)
      if (focus && refresh) {
        const key = ['edit','job','view','action','key'].find(k => focus[k])
        if (key) panel.querySelector('[data-' + key + '="' + CSS.escape(focus[key]) + '"]')?.focus({preventScroll:true})
      }
      if ($('jobs')) {
        $('search').oninput = () => {
          clearTimeout(searchTimer)
          searchTimer = setTimeout(() => browse(1), 180)
        }
        $('filter').onchange = () => browse(1)
        if (job) $('jobs').querySelector('[aria-current]')?.scrollIntoView({block:'nearest'})
      }
    }
    if (pageNumber && focused && document.activeElement === document.body) {
      const target = $(focused)
      if (target) (target.disabled ? $('page') : target)?.focus({preventScroll:true})
    }
    if (!refresh && $('details')) $('details').scrollTop = 0
    if (!refresh) document.querySelector('.history')?.classList.toggle('inspecting', Boolean(job && !pageNumber))
    document.querySelectorAll('nav a').forEach(b => {
      if (view === b.dataset.view) b.setAttribute('aria-current', 'page')
      else b.removeAttribute('aria-current')
    })
  } catch (error) {
    if (requestId !== generation) return
    $('notice').textContent = 'Dashboard unavailable. Reload to reconnect.'
    $('status').textContent = 'Disconnected'
    $('status').className = 'online off'
  } finally {
    if (requestId === generation) {
      pending = null
      flushRefresh()
    }
  }
}

function browse(number) {
  load(view, view === 'queue' ? selectedJob : null, false, number)
}

panel.addEventListener('change', e => {
  if (e.target.id === 'page') browse(e.target.value)
})

const removal = $('removal')
let removing

function closeRemoval() {
  removing = null
  $('remove-file').textContent = ''
  removal.close()
}

function confirmHistoryRemoval(target, kind = target.dataset.remove || 'history') {
  const job = target.closest('[data-history]')
  removing = {kind, id:job?.dataset.history || target.dataset.key}
  $('remove-file').textContent = job?.dataset.source || ''
  let scope = ''
  if (kind === 'after') {
    const {newer, revision, finished} = job.dataset
    removing.revision = revision
    $('remove-title').textContent = `Clear ${newer} newer ${newer === '1' ? 'entry' : 'entries'}?`
    scope = `Keep this job (${finished}) and all earlier jobs. Clear later entries across all pages and filters. `
    $('remove-confirm').textContent = 'Clear newer history'
  } else {
    const all = kind === 'all'
    $('remove-title').textContent = all ? 'Clear all history?' : 'Delete from history?'
    if (all) scope = 'This removes every entry, including jobs outside the current filter. '
    $('remove-confirm').textContent = all ? 'Clear history' : 'Delete entry'
  }
  $('remove-note').textContent = scope + 'Videos and worker logs stay intact.'
  removal.showModal()
}

function confirmRemoval(target, jobs) {
  if (jobs || target.dataset.remove === 'queue') {
    const multiple = jobs?.length > 1
    removing = {kind:'queue', jobs:jobs || [{id:target.dataset.key, added:Number(target.dataset.added)}]}
    $('remove-title').textContent = 'Remove from queue?'
    $('remove-file').textContent = multiple ? jobs.length + ' selected files'
      : target?.closest('.row')?.querySelector('.source-path').textContent || '1 selected file'
    $('remove-note').textContent = multiple ? 'The original files stay in your library. You can queue them again.'
      : 'The original file stays in your library. You can queue it again.'
    $('remove-confirm').textContent = 'Remove'
  } else return confirmHistoryRemoval(target)
  removal.showModal()
}
$('remove-cancel').onclick = closeRemoval
removal.oncancel = closeRemoval
$('remove-confirm').onclick = async () => {
  if (masked || !removing || changingQueue) return
  const item = removing
  closeRemoval()
  await updateDashboard('/remove', item)
}

async function changeQueue(button) {
  if (changingQueue) return
  const action = button.dataset.action
  if (action === 'options') return $('stop-options').showModal()
  const choices = button.closest('dialog')
  const trace = (choices || button).dataset.trace
  choices?.close()
  button.disabled = true
  await updateDashboard('/control', {action, trace})
  button.disabled = false
}

async function updateDashboard(url, data) {
  if (changingQueue) return
  changingQueue = true
  const requestId = ++generation
  clearTimeout(searchTimer)
  pending?.abort()
  pending = null
  try {
    const result = await dashboardFetch(url, {
      method:'POST', headers:{'Content-Type':'application/json','X-Encoder-Mode':'live'},
      body:JSON.stringify(data)
    })
    const moving = url === '/queue/move'
    const conflict = result.status === 409 && (moving || data.kind === 'queue' || data.kind === 'after')
    if (!result.ok && !conflict) throw new Error(result.status === 409 ? await result.text() : 'Unable to update the dashboard.')
    const message = conflict ? await result.text() : ''
    const page = moving && !conflict ? (await result.json()).page : $('page')?.value || 1
    if (requestId !== generation) return
    if (conflict) queueOrder.reset()
    else if (data.kind === 'queue') queueOrder.forget(data.jobs)
    if (message) showToast(message)
    document.querySelector('.history')?.classList.remove('inspecting')
    const job = data.kind === 'after' ? data.id : view === 'queue' ? selectedJob : null
    await load(view, job, false, page)
    if (moving && !conflict) queueOrder.showMoved(data)
  } catch (error) {
    if (requestId === generation) $('notice').textContent = error.message
  } finally {
    changingQueue = false
    flushRefresh()
  }
}

document.addEventListener('click', e => {
  const b = e.target.closest('button, nav a')
  if (!b) return
  if (b.matches('a')) {
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0) return
    e.preventDefault()
  }
  if (b.id === 'add-folder' && !masked) {
    importer.showModal()
    resetPreview()
  }
  if (!masked && !changingQueue && b.dataset.remove) confirmRemoval(b)
  if (b.dataset.action) changeQueue(b)
  if (b.dataset.page) browse(b.dataset.page)
  if (b.dataset.view) navigate(b.dataset.view, b.dataset.job)
  else if (b.dataset.job) {
    if (view === 'queue') {
      const open = b.getAttribute('aria-expanded') === 'true'
      load('queue', open ? null : b.dataset.job, false, $('page')?.value || 1)
    } else if (view === 'history') load('detail', b.dataset.job)
  }
  if (b.id === 'back') document.querySelector('.history').classList.remove('inspecting')
  if (!masked && b.hasAttribute('data-retry')) retryJob(b.closest('[data-history]'))
  if (!masked && b.dataset.edit) {
    const row = b.closest('.row')
    const output = row.querySelector('[data-relative]')
    editing = {id:b.dataset.edit, previous:output.dataset.relative,
      previousBase:output.dataset.base, previousProfile:b.dataset.profile}
    openEditor(row.querySelector('.source-path').textContent, output.textContent, b.dataset.profile, b.dataset.default)
  }
})

function retryJob(row) {
  const {history, source, requeue, profile} = row.dataset
  const file = source.split('/').pop().replace(/\.[^.]+$/, '.mp4')
  const path = requeue || defaultOutput + '/' + file
  const previous = row.hasAttribute('data-completed') ? path.replace(/\.mp4$/i, ' (2).mp4') : path
  editing = {id:history, retry:true, previous}
  openEditor(source, previous, profile)
}

function openEditor(source, path, profile, defaultProfile) {
  $('edit-title').textContent = editing.retry ? 'Add back to queue' : 'Edit job'
  dialog.querySelector('[type=submit]').textContent = editing.retry ? 'Add to queue' : 'Save changes'
  $('profile').options[0].textContent = defaultProfile ? 'Default (' + defaultProfile + ')' : 'Default'
  $('profile').value = profile
  if ($('profile').selectedIndex < 0) $('profile').value = ''
  $('source').textContent = source.split('/').pop()
  $('source-path').textContent = source
  $('invalid').textContent = ''
  const field = $('destination')
  field.value = path
  dialog.showModal()
  field.focus()
  field.setSelectionRange(path.lastIndexOf('/') + 1, path.length - 4)
}

$('cancel').onclick = $('edit-close').onclick = () => dialog.close()
dialog.onclose = () => { editing = null }
dialog.querySelector('form').onsubmit = async e => {
  e.preventDefault()
  if (masked || !editing) return
  const path = $('destination').value.trim()
  if (!/^[^\\:]+\.mp4$/i.test(path) || !path.startsWith('/') || path.slice(1).split('/').some(p => !p || p.trim() !== p || p.startsWith('.'))) {
    $('invalid').textContent = 'Enter the full output path ending in .mp4.'
    return
  }
  const job = editing
  try {
    const result = await dashboardFetch(job.retry ? '/queue/requeue' : '/destination', {
      method:'POST', headers:{'Content-Type':'application/json','X-Encoder-Mode':'live'},
      body:JSON.stringify({...job, path, profile:$('profile').value})
    })
    if (!result.ok) throw new Error(result.status === 409 ? await result.text() : 'Unable to save this job.')
  } catch (error) {
    if (job === editing) $('invalid').textContent = error.message
    return
  }
  if (job !== editing) return
  dialog.close()
  if (job.retry) {
    showToast('Added back to the queue.')
    await navigate('queue', null, 'last')
    panel.querySelector('[data-queued]:last-child')?.scrollIntoView({block:'nearest'})
  } else load(view, null, false, $('page')?.value)
}

const settingsEditor = $('settings-editor')
const settingsText = $('settings-text')
const settingsMessage = $('settings-message')
let revision, settingsRequest, toastTimer

function showToast(message) {
  clearTimeout(toastTimer)
  $('toast').textContent = message
  toastTimer = setTimeout(() => { $('toast').textContent = '' }, 7000)
}

function settingsStatus(message, error = false) {
  settingsMessage.classList.toggle('error', error)
  settingsMessage.textContent = message
}

function closeSettings() {
  settingsRequest?.abort()
  settingsRequest = null
  settingsEditor.close()
  settingsEditor.querySelector('form').reset()
  settingsStatus('')
  revision = null
}

async function exchangeSettings(save) {
  if (masked) return
  const controller = settingsRequest = new AbortController()
  const headers = {'X-Encoder-Mode': 'live'}
  const options = {headers, signal: controller.signal}
  if (save) {
    headers['Content-Type'] = 'application/toml'
    headers['If-Match'] = '"' + revision + '"'
    options.method = 'POST'
    options.body = settingsText.value
  }
  for (const el of [settingsText, $('settings-save'), $('settings-upload'), $('settings-download')]) el.disabled = true
  settingsStatus(save ? 'Saving…' : 'Loading…')
  try {
    const response = await dashboardFetch('/settings', options)
    if (response.status === 413) throw new Error('Settings must be 16 KiB or smaller.')
    const data = await response.json()
    if (!response.ok) throw new Error(data.error)
    if (settingsRequest !== controller) return
    if (save) {
      closeSettings()
      showToast('Settings saved. The next job will use them.')
      refreshDashboard()
      return
    }
    revision = data.revision
    settingsText.value = data.text
    settingsStatus('')
  } catch (error) {
    if (settingsRequest === controller) settingsStatus(error.message, true)
  } finally {
    if (settingsRequest === controller) {
      for (const el of [settingsText, $('settings-save'), $('settings-upload'), $('settings-download')]) el.disabled = !revision
    }
  }
}

if ($('settings')) $('settings').onclick = () => {
  if (masked) return
  $('toast').textContent = ''
  settingsEditor.showModal()
  exchangeSettings(false)
}
$('settings-close').onclick = closeSettings
settingsEditor.oncancel = closeSettings
settingsEditor.querySelector('form').onsubmit = e => {
  e.preventDefault()
  if (revision) exchangeSettings(true)
}
settingsText.oninput = () => settingsStatus('Unsaved changes')
$('settings-upload').onclick = () => $('settings-file').click()
$('settings-file').onchange = async e => {
  const file = e.target.files[0]
  e.target.value = ''
  if (!file || masked) return
  const request = settingsRequest
  if (file.size > 16384) return settingsStatus('Settings must be 16 KiB or smaller.', true)
  try {
    const text = new TextDecoder('utf-8', {fatal:true}).decode(await file.arrayBuffer())
    if (request !== settingsRequest) return
    settingsText.value = text
    settingsStatus('Review the file before saving.')
  } catch {
    if (request === settingsRequest) settingsStatus('Choose a UTF-8 TOML file.', true)
  }
}
$('settings-download').onclick = () => {
  const link = document.createElement('a')
  link.href = URL.createObjectURL(new Blob([settingsText.value], {type:'application/toml'}))
  link.download = 'config.local.toml'
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}
const importer = $('importer'), options = $('import-options'), submit = $('import-submit')
let preview, importing, selectedFiles

function selectFiles(files) {
  selectedFiles = files
  const details = $('selected-files')
  details.open = false
  details.hidden = !files
  details.querySelector('summary').textContent = files
    ? files.length + (files.length === 1 ? ' file selected' : ' files selected') : ''
  const list = details.querySelector('ul')
  list.replaceChildren()
  for (const name of files || []) {
    const item = document.createElement('li')
    item.textContent = name
    list.append(item)
  }
  $('input-path').readOnly = !!files
  $('recursive-field').hidden = $('layout-field').hidden = !!files
}

const defaultOutput = $('output-path').defaultValue
function folderPath(kind) {
  const raw = kind === 'edit' ? $('destination').value.split('/').slice(0,-1).join('/')
    : $(kind + '-path').value
  const path = raw.trim().replace(/\/+$/, '')
  if (!path) return null
  const full = path.startsWith('/') ? path : '/library/' + path
  const parts = full.slice(1).split('/')
  if (parts.some(p => !p || p.startsWith('.') || p.includes('\\'))) return null
  if (kind === 'input') return parts[0] === 'library' && parts.length > 1 ? full : null
  if (parts[0] === 'library' || (parts[0] === 'output' && defaultOutput === '/output')) return full
  return null
}
function resetPreview() {
  preview = null
  $('import-summary').replaceChildren()
  submit.textContent = 'Preview scan'
  const nested = $('recursive').checked
  $('layout').disabled = !nested
  const input = folderPath('input'), output = folderPath('output')
  const beside = $('beside').checked
  $('output-field').hidden = beside
  $('output-path').disabled = beside
  $('beside-path').hidden = !beside || !input
  $('beside-path').textContent = beside && input ? input + '/output' : ''
  submit.disabled = !input || (!beside && (!output || input === output))
  const hint = $('layout-hint')
  if (!input) hint.textContent = $('input-path').value.trim() ? 'Choose a subfolder of /library.' : ''
  else if (!beside && input === output) hint.textContent = 'Choose a different output folder.'
  else if (submit.disabled) hint.textContent = defaultOutput === '/output'
    ? 'Choose a folder in /library or /output.' : 'Choose a folder in /library.'
  else hint.textContent = ''
}
function closeImport() {
  importing?.abort()
  importing = null
  closePicker()
  importer.close()
  options.reset()
  selectFiles()
  for (const node of importer.querySelectorAll('input,select,button')) node.disabled = false
  resetPreview()
}
const picker = $('folder-picker')
let pickerRequest, pickerKind, pickerPath, pickerMount

function checkedVideos() {
  return Array.from($('folders').querySelectorAll('input:checked'), input => input.value)
}
function updateFileButton() {
  const count = checkedVideos().length
  $('use-files').disabled = !count
  $('use-files').textContent = count ? 'Use ' + count + (count === 1 ? ' file' : ' files') : 'Use selected files'
}

function closePicker() {
  pickerRequest?.abort()
  pickerRequest = null
  pickerPath = ''
  picker.close()
  for (const id of ['crumbs','folders','folder-info']) $(id).replaceChildren()
}
function showFolder(path, data) {
  function button(label, target) {
    const b = document.createElement('button')
    b.type = 'button'
    b.textContent = label
    b.setAttribute('aria-label', label)
    b.onclick = () => browseFolder(target)
    return b
  }
  const crumbs = $('crumbs'), list = $('folders')
  crumbs.replaceChildren(button(pickerMount, ''))
  const parts = path ? path.split('/') : []
  parts.forEach((name, i) => crumbs.append(' / ', button(name, parts.slice(0,i+1).join('/'))))
  list.replaceChildren()
  if (path) list.append(button('↑  Parent folder', parts.slice(0,-1).join('/')))
  for (const name of data.folders) list.append(button(name, path ? path + '/' + name : name))
  const canSelect = pickerKind === 'input' && path && data.files.length > 0
  $('use-folder').textContent = pickerKind === 'input' ? 'Use entire folder' : 'Use this folder'
  $('use-folder').dataset.variant = canSelect ? 'outline' : 'default'
  $('use-files').hidden = !canSelect
  if (canSelect) {
    const selected = new Set(folderPath('input') === '/library/' + path ? selectedFiles : [])
    const videos = document.createElement('div')
    videos.className = 'picker-videos'
    const heading = document.createElement('strong')
    heading.textContent = 'Videos in this folder'
    videos.append(heading)
    for (const name of data.files) {
      const file = document.createElement('label')
      const check = document.createElement('input')
      check.type = 'checkbox'
      check.value = name
      check.checked = selected.has(name)
      file.append(check, name)
      videos.append(file)
    }
    videos.onchange = updateFileButton
    list.append(videos)
    updateFileButton()
  }
  list.scrollTop = 0
  const info = pickerKind === 'input' ? data.videos + (data.videos === 1 ? ' video · ' : ' videos · ') : ''
  $('folder-info').textContent = info + data.folders.length + (data.folders.length === 1 ? ' subfolder' : ' subfolders')
  pickerPath = path
  if (pickerKind === 'input') save('lastInputFolder', path)
  $('use-folder').disabled = pickerKind === 'input' && !path
  if ($('use-folder').disabled) $('folder-info').textContent = 'Open a subfolder to select it.'
}
async function browseFolder(path) {
  if (masked) return
  pickerRequest?.abort()
  const controller = pickerRequest = new AbortController()
  $('use-folder').disabled = true
  $('use-files').hidden = true
  $('folder-info').textContent = 'Loading folders…'
  try {
    const action = pickerKind === 'input' ? 'browse' : 'browse_output'
    const data = await libraryRequest({action, folder:path,
      path:pickerMount + (path ? '/' + path : '')}, controller.signal)
    if (pickerRequest === controller) showFolder(path, data)
  } catch (error) {
    if (controller !== pickerRequest) return
    if (!$('crumbs').childElementCount && path) return browseFolder('')
    $('folder-info').textContent = error.message
  }
}
function openMount(mount, path = '') {
  pickerMount = mount
  for (const b of document.querySelectorAll('[data-mount]'))
    b.setAttribute('aria-pressed', b.dataset.mount === mount)
  $('crumbs').replaceChildren()
  $('folders').replaceChildren()
  browseFolder(path)
}
for (const b of document.querySelectorAll('[data-mount]')) {
  b.onclick = () => openMount(b.dataset.mount)
}
for (const button of document.querySelectorAll('[data-browse]')) {
  button.onclick = () => {
    pickerKind = button.dataset.browse
    const input = pickerKind === 'input'
    $('picker-title').textContent = input ? 'Choose a folder or files' : 'Choose output folder'
    if ($('picker-roots')) $('picker-roots').hidden = input
    const full = folderPath(pickerKind) || (input ? '/library/' + preference('lastInputFolder', '') : defaultOutput)
    const [mount, ...parts] = full.slice(1).split('/')
    picker.showModal()
    openMount('/' + mount, parts.join('/'))
  }
}
$('picker-close').onclick = closePicker
picker.oncancel = closePicker
$('use-folder').onclick = () => useFolder()
$('use-files').onclick = () => useFolder(checkedVideos())
function useFolder(files) {
  const path = pickerMount + (pickerPath ? '/' + pickerPath : '')
  closePicker()
  if (pickerKind === 'edit') {
    const file = $('destination').value.split('/').pop() || editing.previous.split('/').pop()
    $('destination').value = path + '/' + file
    $('invalid').textContent = ''
  } else {
    if (pickerKind === 'input') selectFiles(files)
    $(pickerKind + '-path').value = path
    resetPreview()
  }
}
async function libraryRequest(data, signal) {
  const response = await dashboardFetch('/library', {
    method:'POST', signal, body:JSON.stringify(data),
    headers:{'Content-Type':'application/json','X-Encoder-Mode':'live'}
  })
  if (response.status === 413) throw new Error('Too many files selected. Choose a smaller batch.')
  const result = await response.json()
  if (!response.ok) throw new Error(result.error || 'Cannot read this folder.')
  return result
}
function showPlan(data) {
  const summary = $('import-summary')
  const line = text => {
    const p = document.createElement('p')
    p.textContent = text
    summary.append(p)
  }
  const size = data.bytes >= 1e9 ? (data.bytes / 1e9).toFixed(2) + ' GB'
    : data.bytes >= 1e6 ? (data.bytes / 1e6).toFixed(1) + ' MB'
    : data.bytes >= 1000 ? (data.bytes / 1000).toFixed(1) + ' KB' : data.bytes + ' B'
  line(data.count + ' ready of ' + data.found + ' found · ' + size)
  if (data.queued || data.empty)
    line(data.queued + ' already queued · ' + data.empty + ' empty')
  const notice = (message, count, paths) => {
    const warning = document.createElement('div')
    warning.className = 'collision'
    warning.setAttribute('role', 'alert')
    warning.textContent = message
    for (const path of paths) {
      const file = document.createElement('div')
      file.textContent = path
      warning.append(file)
    }
    if (count > paths.length) {
      const more = document.createElement('div')
      more.textContent = '… and ' + (count - paths.length) + ' more'
      warning.append(more)
    }
    summary.append(warning)
  }
  if (data.completed) {
    const files = data.completed === 1 ? '1 file' : data.completed + ' files'
    const message = data.same_settings === data.completed
      ? files + ' previously encoded with these settings.'
      : files + ' processed before.' + (data.same_settings ? ' Same settings for ' + data.same_settings + '.' : '')
    notice(message + ' You can queue ' + (data.completed === 1 ? 'it' : 'them') + ' again.',
      data.completed, data.previous_paths)
  }
  if (data.existing) {
    const message = data.existing === 1 ? '1 output file already exists.' : data.existing + ' output files already exist.'
    notice(message + ' RABBIT will skip these files and won’t overwrite them.',
      data.existing, data.existing_paths.map(path => data.base + '/' + path))
  }
  const other = data.conflicts - data.existing
  if (other) {
    line('Skipping ' + other + ' unavailable or duplicate paths. Try keeping subfolders or a different output folder.')
    for (const dest of data.blocked) line('Skipped · ' + data.base + '/' + dest)
  }
  for (const dest of data.examples) line('→ ' + data.base + '/' + dest)
  if (data.count) {
    preview = data.token
    submit.textContent = 'Queue ' + data.count + (data.count === 1 ? ' file' : ' files')
  }
}
async function scanFolder(action) {
  if (masked || importing || submit.disabled) return
  const token = preview
  resetPreview()
  const controller = importing = new AbortController()
  const summary = $('import-summary')
  summary.textContent = action === 'add' ? 'Adding files…' : 'Scanning…'
  const beside = $('beside').checked
  const data = {action, folder:folderPath('input').slice('/library/'.length), token,
    files:selectedFiles, recursive:!selectedFiles && $('recursive').checked,
    layout:$('layout').value, beside, output:beside ? undefined : folderPath('output'),
    profile:$('import-profile').value}
  for (const node of importer.querySelectorAll('input,select,button')) node.disabled = true
  $('import-close').disabled = action === 'add'
  try {
    const result = await libraryRequest(data, controller.signal)
    if (controller !== importing) return
    summary.replaceChildren()
    if (action === 'preview') {
      save('lastInputFolder', data.folder)
      showPlan(result)
    } else {
      closeImport()
      navigate('queue')
    }
  } catch (error) {
    if (controller === importing) summary.textContent = error.message
  } finally {
    if (controller === importing) {
      importing = null
      for (const node of importer.querySelectorAll('input,select,button')) node.disabled = false
      $('layout').disabled = !$('recursive').checked
      $('output-path').disabled = $('beside').checked
    }
  }
}
options.oninput = resetPreview
options.onsubmit = e => {
  e.preventDefault()
  scanFolder(preview ? 'add' : 'preview')
}
$('import-close').onclick = closeImport
importer.oncancel = e => {
  e.preventDefault()
  if (!$('import-close').disabled) closeImport()
}

let updates, needsRefresh = false

function refreshDashboard() {
  needsRefresh = true
  flushRefresh()
}

function flushRefresh() {
  if (!needsRefresh || changingQueue || pending || queueOrder.busy() || document.querySelector('dialog[open]') || document.hidden) return
  const page = view === 'history' || view === 'queue' ? $('page')?.value || 1 : null
  load(view, selectedJob, true, page)
}

function disconnectUpdates() {
  updates?.close()
  updates = null
}

function connectUpdates() {
  if (document.hidden || updates) return
  updates = new EventSource('/events')
  updates.onmessage = refreshDashboard
  updates.onerror = () => {
    $('status').textContent = 'Disconnected'
    $('status').className = 'online off'
    // EventSource hides HTTP errors. A regular request handles expired sessions.
    if (updates.readyState === EventSource.CLOSED) refreshDashboard()
  }
}

document.addEventListener('close', flushRefresh, true)
window.addEventListener('pagehide', disconnectUpdates)
document.addEventListener('visibilitychange', () => document.hidden ? disconnectUpdates() : connectUpdates())
privacy(preference('masked', 'true') !== 'false', true)
connectUpdates()
