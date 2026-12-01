// Static E-Commerce Dashboard Data
// This replaces the backend API calls with comprehensive static data

export const ecommerceStaticData = {
  // Core Metrics
  metrics: {
    totalRevenue: {
      value: '$125,430',
      change: '+12.5%',
      trend: 'up',
      previousValue: '$111,480'
    },
    totalOrders: {
      value: '1,234',
      change: '+8.2%',
      trend: 'up',
      previousValue: '1,141'
    },
    averageOrderValue: {
      value: '$101.65',
      change: '+3.1%',
      trend: 'up',
      previousValue: '$98.58'
    },
    conversionRate: {
      value: '2.4%',
      change: '+0.8%',
      trend: 'up',
      previousValue: '2.2%'
    },
    // Additional Metrics
    totalCustomers: {
      value: '8,456',     
      change: '+15.3%',
      trend: 'up',
      previousValue: '7,334'
    },
    repeatCustomers: {
      value: '3,221',
      change: '+22.1%',
      trend: 'up',
      previousValue: '2,638'
    },
    cartAbandonmentRate: {
      value: '18.5%',
      change: '-2.1%',
      trend: 'down',
      previousValue: '20.6%'
    },
    averageSessionDuration: {
      value: '4m 32s',
      change: '+12.3%',
      trend: 'up',
      previousValue: '4m 2s'
    },
    mobileConversionRate: {
      value: '1.8%',
      change: '+0.5%',
      trend: 'up',
      previousValue: '1.7%'
    },
    desktopConversionRate: {
      value: '3.2%',
      change: '+0.9%',
      trend: 'up',
      previousValue: '3.0%'
    }
  },

  // Revenue Trend (Monthly)
  revenueTrend: {
    x_axis: ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'],
    y_axis: [45000, 52000, 48000, 61000, 55000, 68000, 72000, 81000, 78000, 92000, 85000, 101000],
    series: 'Revenue',
    currency: 'USD'
  },

  // Top Products by Sales
  topProducts: {
    x_axis: ['Laptop Pro', 'Smartphone X', 'Wireless Headphones', 'Gaming Console', 'Smart Watch', 'Tablet Air', 'Bluetooth Speaker', 'Fitness Tracker'],
    y_axis: [12500, 9800, 8700, 7200, 6500, 5800, 5200, 4800],
    series: 'Sales',
    currency: 'USD'
  },

  // Sales by Category
  salesByCategory: {
    labels: ['Electronics', 'Clothing', 'Home & Garden', 'Books', 'Sports', 'Beauty', 'Toys', 'Automotive'],
    values: [35, 25, 20, 12, 8, 6, 4, 3],
    series: 'Sales Distribution',
    colors: ['#3B82F6', '#EF4444', '#10B981', '#F59E0B', '#8B5CF6', '#EC4899', '#06B6D4', '#84CC16']
  },

  // Customer Satisfaction
  customerSatisfaction: {
    value: 4.2,
    max: 5,
    series: 'Satisfaction Score',
    totalReviews: 1247,
    positiveReviews: 1047,
    neutralReviews: 156,
    negativeReviews: 44
  },

  // Recent Orders
  recentOrders: {
    columns: ['Order ID', 'Customer', 'Product', 'Amount', 'Status', 'Date'],
    rows: [
      ['#12345', 'John Doe', 'Laptop Pro', '$1,299.99', 'Delivered', '2024-01-15'],
      ['#12346', 'Jane Smith', 'Smartphone X', '$899.99', 'Shipped', '2024-01-15'],
      ['#12347', 'Bob Johnson', 'Wireless Headphones', '$199.99', 'Processing', '2024-01-14'],
      ['#12348', 'Alice Brown', 'Gaming Console', '$499.99', 'Delivered', '2024-01-14'],
      ['#12349', 'Charlie Wilson', 'Smart Watch', '$299.99', 'Shipped', '2024-01-13'],
      ['#12350', 'Diana Prince', 'Tablet Air', '$599.99', 'Processing', '2024-01-13'],
      ['#12351', 'Eve Adams', 'Bluetooth Speaker', '$89.99', 'Delivered', '2024-01-12'],
      ['#12352', 'Frank Miller', 'Fitness Tracker', '$149.99', 'Shipped', '2024-01-12'],
      ['#12353', 'Grace Lee', 'Laptop Pro', '$1,299.99', 'Processing', '2024-01-11'],
      ['#12354', 'Henry Chen', 'Smartphone X', '$899.99', 'Delivered', '2024-01-11']
    ]
  },

  // Additional Analytics Data

  // Traffic Sources
  trafficSources: {
    labels: ['Organic Search', 'Direct', 'Social Media', 'Email', 'Referral', 'Paid Search'],
    values: [45, 25, 15, 8, 5, 2],
    series: 'Traffic Sources',
    colors: ['#3B82F6', '#10B981', '#F59E0B', '#EF4444', '#8B5CF6', '#EC4899']
  },

  // Device Usage
  deviceUsage: {
    labels: ['Desktop', 'Mobile', 'Tablet'],
    values: [52, 41, 7],
    series: 'Device Usage',
    colors: ['#3B82F6', '#10B981', '#F59E0B']
  },

  // Geographic Distribution
  geographicDistribution: {
    labels: ['United States', 'Canada', 'United Kingdom', 'Germany', 'Australia', 'Others'],
    values: [65, 12, 8, 6, 4, 5],
    series: 'Geographic Distribution',
    colors: ['#3B82F6', '#10B981', '#F59E0B', '#EF4444', '#8B5CF6', '#6B7280']
  },

  // Customer Lifetime Value Trend
  customerLifetimeValue: {
    x_axis: ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun'],
    y_axis: [450, 480, 520, 490, 550, 580],
    series: 'Customer Lifetime Value',
    currency: 'USD'
  },

  // Return Rate by Category
  returnRateByCategory: {
    x_axis: ['Electronics', 'Clothing', 'Home & Garden', 'Books', 'Sports', 'Beauty'],
    y_axis: [2.1, 8.5, 3.2, 1.8, 4.7, 6.3],
    series: 'Return Rate (%)'
  },

  // Inventory Levels
  inventoryLevels: {
    x_axis: ['Laptop Pro', 'Smartphone X', 'Wireless Headphones', 'Gaming Console', 'Smart Watch', 'Tablet Air'],
    y_axis: [85, 92, 78, 65, 88, 73],
    series: 'Stock Level (%)'
  },

  // Marketing Campaign Performance
  marketingCampaigns: {
    labels: ['Email Campaign', 'Social Ads', 'Google Ads', 'Influencer', 'Retargeting', 'Affiliate'],
    values: [12500, 8900, 15600, 7200, 10300, 6800],
    series: 'Revenue Generated',
    currency: 'USD'
  },

  // Customer Demographics
  customerDemographics: {
    ageGroups: {
      labels: ['18-24', '25-34', '35-44', '45-54', '55-64', '65+'],
      values: [15, 32, 28, 16, 7, 2],
      series: 'Age Distribution'
    },
    genderDistribution: {
      labels: ['Male', 'Female', 'Other'],
      values: [48, 49, 3],
      series: 'Gender Distribution'
    }
  },

  // Seasonal Trends
  seasonalTrends: {
    x_axis: ['Q1', 'Q2', 'Q3', 'Q4'],
    revenue: [125000, 145000, 135000, 185000],
    orders: [1234, 1456, 1345, 1890],
    customers: [8456, 9234, 8765, 11234],
    series: 'Quarterly Performance'
  },

  // Product Performance Metrics
  productPerformance: {
    topPerforming: [
      { name: 'Laptop Pro', revenue: 12500, units: 96, margin: 28.5 },
      { name: 'Smartphone X', revenue: 9800, units: 109, margin: 22.3 },
      { name: 'Wireless Headphones', revenue: 8700, units: 435, margin: 35.7 },
      { name: 'Gaming Console', revenue: 7200, units: 144, margin: 18.9 },
      { name: 'Smart Watch', revenue: 6500, units: 217, margin: 31.2 }
    ],
    lowPerforming: [
      { name: 'Bluetooth Speaker', revenue: 5200, units: 578, margin: 25.4 },
      { name: 'Fitness Tracker', revenue: 4800, units: 320, margin: 29.8 },
      { name: 'Tablet Air', revenue: 5800, units: 97, margin: 24.1 }
    ]
  },

  // Customer Behavior Analytics
  customerBehavior: {
    averageTimeToPurchase: '2.3 days',
    mostActiveHours: '2:00 PM - 4:00 PM',
    peakShoppingDays: ['Monday', 'Wednesday', 'Friday'],
    averagePageViews: 4.7,
    bounceRate: '32.5%',
    averageCartValue: '$156.78'
  },

  // Financial Metrics
  financialMetrics: {
    grossProfitMargin: '68.5%',
    netProfitMargin: '24.3%',
    operatingExpenses: '$28,450',
    marketingSpend: '$12,300',
    customerAcquisitionCost: '$45.20',
    customerLifetimeValue: '$580.00',
    paybackPeriod: '12.8 months'
  }
};

// Helper function to get data by key
export const getEcommerceData = (dataKey) => {
  return ecommerceStaticData[dataKey] || null;
};

// Helper function to get all metrics
export const getAllMetrics = () => {
  return ecommerceStaticData.metrics;
};

// Helper function to get specific metric
export const getMetric = (metricKey) => {
  return ecommerceStaticData.metrics[metricKey] || null;
}; 