const $ = id => document.getElementById(id)
const panel = $('panel')
const dialog = $('editor')
let view = pageFromURL(), generation = 0, pending, editing, searchTimer, selectedJob

function pageFromURL() {
  return location.pathname.slice(1) || 'overview'
}

function navigate(page, job) {
  const path = page === 'overview' ? '/' : '/' + page
  if (location.pathname !== path) history.pushState(null, '', path)
  load(page, job)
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

let changingQueue = false
let masked = true
function privacy(hide) {
  const page = $('page')?.value
  masked = hide
  closeImport()
  closeSettings()
  closeRemoval()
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
  load(view, selectedJob, false, page)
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
  if (e.persisted) privacy(preference('masked', 'true') !== 'false')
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
  if (page !== 'detail') view = page
  selectedJob = job
  try {
    const result = await dashboardFetch('/panel?' + params, {signal: pending.signal, cache: 'no-store'})
    if (!result.ok) throw new Error()
    const html = await result.text()
    if (requestId !== generation || (refresh && document.querySelector('dialog[open]'))) return
    $('notice').textContent = ''
    const fragment = document.createElement('template')
    fragment.innerHTML = html
    const status = fragment.content.firstElementChild.dataset
    $('status').textContent = status.status
    $('status').className = status.online === '1' ? 'online' : 'online off'
    if (refresh) {
      // Match visible events even when new entries arrive above an open log.
      const expanded = new Set([...panel.querySelectorAll('details[open]')].map(row => row.textContent))
      if (expanded.size) {
        for (const row of fragment.content.querySelectorAll('details')) {
          if (expanded.has(row.textContent)) row.open = true
        }
        const technical = fragment.content.querySelector('#technical-log')
        if (technical && $('technical-log')?.open) technical.open = true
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
      panel.replaceChildren(fragment.content)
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
    if (job && !refresh && !pageNumber) document.querySelector('.history')?.classList.add('inspecting')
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
    if (requestId === generation) pending = null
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

function confirmRemoval(button) {
  const {remove:kind, key:id, added} = button.dataset
  removing = {kind, id}
  if (kind === 'queue') removing.added = Number(added)
  const queue = kind === 'queue', all = kind === 'all'
  $('remove-title').textContent = queue ? 'Remove from queue?' : all ? 'Clear all history?' : 'Delete from history?'
  $('remove-file').textContent = all ? '' : queue
    ? button.closest('.row').querySelector('.source-path').textContent
    : $('inspector').querySelector('.media-path').textContent
  $('remove-note').textContent = queue ? 'The original file stays in your library. You can queue it again.'
    : (all ? 'This removes every entry, including jobs outside the current filter. ' : '')
      + 'Videos and worker logs stay intact. Completed videos will still be skipped on rescan.'
  $('remove-confirm').textContent = queue ? 'Remove' : all ? 'Clear history' : 'Delete entry'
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
    if (!result.ok) throw new Error(result.status === 409 ? await result.text() : 'Unable to update the dashboard.')
    if (requestId !== generation) return
    document.querySelector('.history')?.classList.remove('inspecting')
    await load(view, view === 'queue' ? selectedJob : null, false, $('page')?.value || 1)
  } catch (error) {
    if (requestId === generation) $('notice').textContent = error.message
  } finally {
    changingQueue = false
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
    else navigate('history', b.dataset.job)
  }
  if (b.id === 'back') document.querySelector('.history').classList.remove('inspecting')
  if (!masked && b.dataset.edit) {
    const row = b.closest('.row')
    const output = row.querySelector('[data-relative]')
    editing = {id:b.dataset.edit, previous:output.dataset.relative,
      previousBase:output.dataset.base, previousProfile:b.dataset.profile}
    $('profile').options[0].textContent = 'Default (' + b.dataset.default + ')'
    $('profile').value = b.dataset.profile
    $('source').textContent = row.querySelector('.title').textContent
    $('source-path').textContent = row.querySelector('.source-path').textContent
    $('destination').value = output.textContent
    $('invalid').textContent = ''
    dialog.showModal()
    const field = $('destination')
    field.focus()
    field.setSelectionRange(field.value.lastIndexOf('/') + 1, field.value.length - 4)
  }
})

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
    const result = await dashboardFetch('/destination', {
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
  load(view, null, false, $('page')?.value)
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
      showToast(data.pending ? 'Settings saved. Restart RABBIT to apply changes.' : 'Settings saved.')
      return
    }
    revision = data.revision
    settingsText.value = data.text
    settingsStatus(data.pending ? 'Restart RABBIT to apply changes.' : '')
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
let preview, importing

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
  $('beside-path').hidden = !beside
  $('beside-path').textContent = !beside ? '' : input ? input + '/output' : 'Choose an input folder first.'
  submit.disabled = !input || (!beside && (!output || input === output))
  const hint = $('layout-hint')
  if (!input) hint.textContent = 'Choose a subfolder of /library to preview the scan.'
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
  for (const node of importer.querySelectorAll('input,select,button')) node.disabled = false
  resetPreview()
  $('layout-hint').replaceChildren()
}
const picker = $('folder-picker')
let pickerRequest, pickerKind, pickerPath, pickerMount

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
  if (pickerKind === 'input' && data.files.length) {
    const videos = document.createElement('div')
    videos.className = 'picker-videos'
    const heading = document.createElement('strong')
    heading.textContent = 'Videos in this folder (' + data.files.length + ')'
    videos.append(heading)
    for (const name of data.files) {
      const file = document.createElement('div')
      file.textContent = name
      videos.append(file)
    }
    list.append(videos)
  }
  list.scrollTop = 0
  const info = pickerKind === 'input' ? data.videos + ' videos here · ' : ''
  $('folder-info').textContent = info + data.folders.length + ' subfolders'
  pickerPath = path
  $('use-folder').disabled = pickerKind === 'input' && !path
  if ($('use-folder').disabled) $('folder-info').textContent = 'Open a subfolder to select it.'
}
async function browseFolder(path) {
  if (masked) return
  pickerRequest?.abort()
  const controller = pickerRequest = new AbortController()
  $('use-folder').disabled = true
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
    $('picker-title').textContent = input ? 'Choose input folder' : 'Choose output folder'
    if ($('picker-roots')) $('picker-roots').hidden = input
    const full = folderPath(pickerKind) || (input ? '/library' : defaultOutput)
    const [mount, ...parts] = full.slice(1).split('/')
    picker.showModal()
    openMount('/' + mount, parts.join('/'))
  }
}
$('picker-close').onclick = closePicker
picker.oncancel = closePicker
$('use-folder').onclick = () => {
  const path = pickerMount + (pickerPath ? '/' + pickerPath : '')
  closePicker()
  if (pickerKind === 'edit') {
    const file = $('destination').value.split('/').pop() || editing.previous.split('/').pop()
    $('destination').value = path + '/' + file
    $('invalid').textContent = ''
  } else {
    $(pickerKind + '-path').value = path
    resetPreview()
  }
}
async function libraryRequest(data, signal) {
  const response = await dashboardFetch('/library', {
    method:'POST', signal, body:JSON.stringify(data),
    headers:{'Content-Type':'application/json','X-Encoder-Mode':'live'}
  })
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
  if (data.queued || data.completed || data.empty)
    line(data.queued + ' already queued · ' + data.completed + ' completed · ' + data.empty + ' empty')
  if (data.existing) {
    const warning = document.createElement('div')
    warning.className = 'collision'
    warning.setAttribute('role', 'alert')
    warning.textContent = (data.existing === 1 ? '1 output file already exists.' : data.existing + ' output files already exist.')
      + ' RABBIT will skip these files and won’t overwrite them.'
    for (const path of data.existing_paths) {
      const file = document.createElement('div')
      file.textContent = data.base + '/' + path
      warning.append(file)
    }
    if (data.existing > data.existing_paths.length) {
      const more = document.createElement('div')
      more.textContent = '… and ' + (data.existing - data.existing_paths.length) + ' more'
      warning.append(more)
    }
    summary.append(warning)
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
  const data = {action, folder:folderPath('input').slice('/library/'.length), token, recursive:$('recursive').checked,
    layout:$('layout').value, beside, output:beside ? undefined : folderPath('output'),
    profile:$('import-profile').value}
  for (const node of importer.querySelectorAll('input,select,button')) node.disabled = true
  $('import-close').disabled = action === 'add'
  try {
    const result = await libraryRequest(data, controller.signal)
    if (controller !== importing) return
    summary.replaceChildren()
    if (action === 'preview') showPlan(result)
    else {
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

privacy(preference('masked', 'true') !== 'false')
setInterval(() => {
  if (changingQueue || pending || document.querySelector('dialog[open]') || document.hidden) return
  const page = view === 'history' || view === 'queue' ? $('page')?.value || 1 : null
  load(view, selectedJob, true, page)
}, Number(document.body.dataset.refresh) * 1000)
