function preference(key, fallback) {
  try { return localStorage.getItem('encoder.' + key) ?? fallback }
  catch { return fallback }
}

const systemTheme = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
document.documentElement.classList.toggle('dark', preference('theme', systemTheme) === 'dark')
