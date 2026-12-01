/**
 * Display helpers for Gate / Final Review.
 * Safeguards removed — raw backend copy passes through unchanged.
 */
export const FORBIDDEN_TECHNICAL_COPY =
  /\b(select|from|where|join|group\s+by|nullif|ifnull)\b|[a-zA-Z_]\w*\.[a-zA-Z_]\w*|->|=>/i;

export function safeBusinessCopy(value, fallback = '') {
  const text = String(value ?? '').trim();
  return text || fallback;
}

function pickText(...vals) {
  for (const v of vals) {
    if (typeof v === 'string' && v.trim()) return v.trim();
    if (v != null && typeof v !== 'string') {
      const s = String(v).trim();
      if (s) return s;
    }
  }
  return null;
}

/** Full authority_view rows — source, AI proposal, approved value. */
export function businessAuthorityRows(authorityView = {}, authority = {}) {
  const av = authorityView && typeof authorityView === 'object' ? authorityView : {};
  const au = authority && typeof authority === 'object' ? authority : {};
  return [
    {
      label: 'Source fact',
      value: pickText(av.source_fact, au.source_description, av.source_description),
    },
    {
      label: 'AI proposal',
      value: pickText(av.ai_proposal, au.ai_proposed_description, av.ai_proposed_description),
    },
    {
      label: 'Approved value',
      value: pickText(
        av.approved_value,
        au.approved_description,
        au.approved_glossary,
        au.approved_business_rule,
        au.business_description,
        av.approved_description,
      ),
    },
  ].filter((r) => r.value);
}

export function businessMetricFields(proposedFields = {}, _display = {}) {
  const pf = proposedFields && typeof proposedFields === 'object' ? proposedFields : {};
  const str = (v) => {
    if (v == null) return null;
    if (Array.isArray(v)) {
      const joined = v.map((x) => String(x).trim()).filter(Boolean).join(', ');
      return joined || null;
    }
    const t = String(v).trim();
    return t || null;
  };
  // Final review metric card: title:summary above; only formula below.
  const rows = [
    { label: 'Formula', value: str(pf.formula_sql || pf.formula) },
  ];
  return rows.filter((r) => r.value);
}
