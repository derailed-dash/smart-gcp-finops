export function currencyCodeToSymbol(code?: string, fallback = '£'): string {
  const normalized = (code || '').trim().toUpperCase()
  if (!normalized) return fallback
  if (normalized === 'GBP') return '£'
  if (normalized === 'USD') return '$'
  if (normalized === 'EUR') return '€'
  return `${normalized} `
}

export function formatSignedCurrency(value: number, symbol: string, decimals = 2): string {
  const rounded = Number(value.toFixed(decimals))
  const sign = rounded >= 0 ? '+' : '-'
  const formatted = Math.abs(rounded).toLocaleString(undefined, {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })
  return `${sign}${symbol}${formatted}`
}

export function formatUnsignedCurrency(value: number, symbol: string, decimals = 2): string {
  const normalised = Math.abs(value) < 0.005 ? 0 : value
  const rounded = Number(normalised.toFixed(decimals))
  const sign = rounded < 0 ? '-' : ''
  const formatted = Math.abs(rounded).toLocaleString(undefined, {
    minimumFractionDigits: 0,
    maximumFractionDigits: decimals,
  })
  return `${sign}${symbol}${formatted}`
}

export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false
  let copied = false
  if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      copied = true
    } catch {
      // Fall through to legacy textarea copy when Clipboard API rejects (e.g. unfocused doc)
    }
  }
  if (!copied) {
    const textarea = document.createElement('textarea')
    textarea.value = text
    textarea.style.position = 'fixed'
    textarea.style.opacity = '0'
    document.body.appendChild(textarea)
    try {
      textarea.focus()
      textarea.select()
      copied = document.execCommand('copy')
    } finally {
      document.body.removeChild(textarea)
    }
  }
  return copied
}
