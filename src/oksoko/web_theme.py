"""Shared color palette for the local browser screens."""

THEME_CSS = b"""
:root {
  color-scheme: light dark;
  --brand-petrol: #063849;
  --brand-copper: #a46442;
  --brand-cream: #fbf6ed;
  --brand-stroke: #d8ccbd;
  --brand-neutral: #ede3d6;
  --paper: var(--brand-cream);
  --sidebar: #f3ece0;
  --surface: #fffcf6;
  --ink: var(--brand-petrol);
  --muted: #465b5f;
  --rule: var(--brand-stroke);
  --quiet: var(--brand-neutral);
  --accent: var(--brand-petrol);
  --on-accent: var(--brand-cream);
  --focus: var(--brand-copper);
  --error: #8a472c;
  --attention: #81452d;
  --attention-surface: #f4e2d7;
  --overlay: rgb(6 56 73 / .55);
}
@media (prefers-color-scheme: dark) {
  :root {
    --paper: #102830;
    --sidebar: #0c2028;
    --surface: #163640;
    --ink: var(--brand-cream);
    --muted: #c1d2d1;
    --rule: #496368;
    --quiet: #244650;
    --accent: #bbdcdd;
    --on-accent: var(--brand-petrol);
    --focus: #e5ac8a;
    --error: #f0bea2;
    --attention: #f5c6a9;
    --attention-surface: #49352c;
    --overlay: rgb(6 18 23 / .68);
  }
}
"""
