// Reading and showing typed amounts, shared by the app and the editor: an
// amount is read in the same number format it is shown in.

const LATIN_DIGITS = '0123456789';

// How a locale writes numbers: its digits, decimal and group marks, and the
// size of the groups before the last one (2 in India, else 3).
function numberFormat(locale) {
  const parts = new Intl.NumberFormat(locale).formatToParts(1234567.5);
  const value = type => (parts.find(p => p.type === type) || {}).value || '';
  return {
    digits: Array.from(new Intl.NumberFormat(locale, { useGrouping: false }).format(9876543210)).reverse(),
    decimal: value('decimal'),
    group: value('group').replace(/\s/, ' ').replace('\u2019', "'"),
    middle: parts.filter(p => p.type === 'integer')[1]?.value.length || 3,
  };
}

// Decimals shown and accepted: the currency's, but at least 2.
const amountDecimals = decimals => Math.max(2, Number(decimals) || 0);

function formatAmount(value, locale, decimals = 2, options = {}) {
  const n = amountDecimals(decimals);
  return Number(value).toLocaleString(locale, { minimumFractionDigits: n, maximumFractionDigits: n, ...options });
}

// The number a text typed in the locale's format stands for, or null when
// it isn't one or could be read in more than one way, e.g. "12.75" where the
// dot groups thousands, or "1.234" where it is the decimal mark of a
// currency with 2 decimals.
function parseAmount(text, locale, decimals = 2) {
  const f = numberFormat(locale);
  let s = Array.from(String(text).replace(/[\u200e\u200f\u061c]/g, '').trim(),
    c => (f.digits.includes(c) ? LATIN_DIGITS[f.digits.indexOf(c)] : c)).join('')
    .replace(/\s/g, ' ').replace(/\u2019/g, "'").replace(/^\u2212/, '-');
  const sign = s.startsWith('-') ? '-' : '';
  if (sign) s = s.slice(1);

  // A dot or comma the locale has no use for is a decimal mark too (a number
  // pad's), unless 3 digits after it make it look like a group mark.
  let mark = f.decimal;
  let most = amountDecimals(decimals);
  if (!s.includes(mark)) {
    const other = ['.', ','].find(c => c !== f.decimal && c !== f.group && s.includes(c));
    if (other) [mark, most] = [other, 2];
  }
  const [whole, fraction, ...rest] = s.split(mark);
  if (rest.length || (fraction !== undefined && !(/^\d+$/.test(fraction) && fraction.length <= most))) return null;

  let digits = whole;
  for (const g of new Set([f.group, ' '])) {
    if (!g || !whole.includes(g)) continue;
    const groups = whole.split(g);
    // With a decimal mark the group marks can't be mistaken for one, so they
    // may be out of place, as after deleting a digit of "1,234.50".
    const inPlace = /^[1-9]/.test(whole) && groups[0].length <= f.middle && groups[groups.length - 1].length === 3
      && groups.slice(1, -1).every(x => x.length === f.middle);
    if (fraction === undefined && !inPlace) return null;
    digits = groups.join('');
    break;
  }
  if (!/^\d*$/.test(digits) || (digits === '' && fraction === undefined)) return null;
  return Number(`${sign}${digits || '0'}.${fraction || '0'}`);
}

// What to tell someone whose amount parseAmount() refused.
function amountHint(text, locale, decimals = 2) {
  return `Can't read "${text}" as an amount. Type it like ${formatAmount(1234.5, locale, decimals)}.`;
}
