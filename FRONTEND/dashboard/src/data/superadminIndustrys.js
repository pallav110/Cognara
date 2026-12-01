export const SUPERADMIN_INITIAL_INDUSTRIES = [
  {
    id: 'ind-1',
    code: 'ELEC',
    name: 'Electronics',
    description: 'Devices, gadgets, and accessories.',
    file_names: [],
    created_at: '2026-03-01T09:30:00Z',
  },
  {
    id: 'ind-2',
    code: 'HOME',
    name: 'Home & Kitchen',
    description: 'Home decor, kitchen tools, and essentials.',
    file_names: [],
    created_at: '2026-03-03T12:15:00Z',
  },
  {
    id: 'ind-3',
    code: 'FASH',
    name: 'Fashion',
    description: 'Clothing, footwear, and lifestyle items.',
    file_names: [],
    created_at: '2026-03-08T16:45:00Z',
  },
];

export const SUPERADMIN_INDUSTRY_OPTIONS = SUPERADMIN_INITIAL_INDUSTRIES.map((i) => i.name);