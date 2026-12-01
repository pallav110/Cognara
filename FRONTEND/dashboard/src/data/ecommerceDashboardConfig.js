import { ecommerceStaticData } from './ecommerceStaticData';

// E-Commerce Dashboard widget layout configuration
// Extracted from DashboardPage.jsx to reduce component size

export const ecommerceDashboardData = {
  id: 'ecommerce-dashboard',
  name: 'E-Commerce',
  description: 'Comprehensive E-Commerce Analytics Dashboard',
  widgets: [
    {
      id: 'total-revenue',
      title: 'Total Revenue',
      chart_type: 'metric',
      position: { x: 0, y: 0 },
      size: { width: 300, height: 150 },
      data: ecommerceStaticData.metrics.totalRevenue
    },
    {
      id: 'total-orders',
      title: 'Total Orders',
      chart_type: 'metric',
      position: { x: 320, y: 0 },
      size: { width: 300, height: 150 },
      data: ecommerceStaticData.metrics.totalOrders
    },
    {
      id: 'average-order-value',
      title: 'Average Order Value',
      chart_type: 'metric',
      position: { x: 640, y: 0 },
      size: { width: 300, height: 150 },
      data: ecommerceStaticData.metrics.averageOrderValue
    },
    {
      id: 'conversion-rate',
      title: 'Conversion Rate',
      chart_type: 'metric',
      position: { x: 960, y: 0 },
      size: { width: 300, height: 150 },
      data: ecommerceStaticData.metrics.conversionRate
    },
    {
      id: 'revenue-trend',
      title: 'Revenue Trend',
      chart_type: 'line',
      position: { x: 0, y: 170 },
      size: { width: 600, height: 300 },
      data: ecommerceStaticData.revenueTrend
    },
    {
      id: 'top-products',
      title: 'Top Products by Sales',
      chart_type: 'bar',
      position: { x: 620, y: 170 },
      size: { width: 640, height: 300 },
      data: ecommerceStaticData.topProducts
    },
    {
      id: 'sales-by-category',
      title: 'Sales by Category',
      chart_type: 'pie',
      position: { x: 0, y: 490 },
      size: { width: 400, height: 300 },
      data: ecommerceStaticData.salesByCategory
    },
    {
      id: 'customer-satisfaction',
      title: 'Customer Satisfaction Score',
      chart_type: 'gauge',
      position: { x: 420, y: 490 },
      size: { width: 300, height: 300 },
      data: {
        value: 4.2,
        max: 5,
        series: 'Satisfaction'
      }
    },
    {
      id: 'recent-orders',
      title: 'Recent Orders',
      chart_type: 'table',
      position: { x: 740, y: 490 },
      size: { width: 520, height: 300 },
      data: {
        columns: ['Order ID', 'Customer', 'Product', 'Amount', 'Status'],
        rows: [
          ['#12345', 'John Doe', 'Product A', '$125.00', 'Delivered'],
          ['#12346', 'Jane Smith', 'Product B', '$89.99', 'Shipped'],
          ['#12347', 'Bob Johnson', 'Product C', '$234.50', 'Processing'],
          ['#12348', 'Alice Brown', 'Product D', '$67.25', 'Delivered'],
          ['#12349', 'Charlie Wilson', 'Product E', '$156.75', 'Shipped']
        ]
      }
    }
  ]
};

// Additional chart data used by the comprehensive e-commerce dashboard
export const ecommerceChartData = {
  customerRetention: {
    x_axis: 'Month',
    y_axis: 'Retention Rate',
    data: [
      { Month: 'Jan', 'Retention Rate': 85 },
      { Month: 'Feb', 'Retention Rate': 87 },
      { Month: 'Mar', 'Retention Rate': 89 },
      { Month: 'Apr', 'Retention Rate': 91 },
      { Month: 'May', 'Retention Rate': 88 },
      { Month: 'Jun', 'Retention Rate': 92 },
      { Month: 'Jul', 'Retention Rate': 94 },
      { Month: 'Aug', 'Retention Rate': 90 },
      { Month: 'Sep', 'Retention Rate': 93 },
      { Month: 'Oct', 'Retention Rate': 95 },
      { Month: 'Nov', 'Retention Rate': 96 },
      { Month: 'Dec', 'Retention Rate': 97 }
    ]
  },

  trafficSources: {
    labels: ['Organic Search', 'Direct', 'Social Media', 'Email', 'Referral', 'Paid Ads'],
    values: [40, 25, 15, 12, 5, 3],
    series: 'Traffic Sources'
  },

  mobileVsDesktop: {
    x_axis: 'Device',
    y_axis: 'Sales',
    data: [
      { Device: 'Mobile', Sales: 65000 },
      { Device: 'Desktop', Sales: 45000 },
      { Device: 'Tablet', Sales: 15000 }
    ]
  },

  seasonalTrends: {
    x_axis: 'Month',
    y_axis: 'Sales',
    data: [
      { Month: 'Jan', Sales: 45000 },
      { Month: 'Feb', Sales: 42000 },
      { Month: 'Mar', Sales: 48000 },
      { Month: 'Apr', Sales: 52000 },
      { Month: 'May', Sales: 58000 },
      { Month: 'Jun', Sales: 62000 },
      { Month: 'Jul', Sales: 68000 },
      { Month: 'Aug', Sales: 72000 },
      { Month: 'Sep', Sales: 78000 },
      { Month: 'Oct', Sales: 85000 },
      { Month: 'Nov', Sales: 95000 },
      { Month: 'Dec', Sales: 110000 }
    ]
  },

  topCategories: {
    x_axis: 'Category',
    y_axis: 'Revenue',
    data: [
      { Category: 'Electronics', Revenue: 45000 },
      { Category: 'Clothing', Revenue: 32000 },
      { Category: 'Home & Garden', Revenue: 28000 },
      { Category: 'Beauty & Health', Revenue: 22000 },
      { Category: 'Books & Media', Revenue: 18000 },
      { Category: 'Sports & Outdoors', Revenue: 15000 },
      { Category: 'Toys & Games', Revenue: 12000 },
      { Category: 'Automotive', Revenue: 8000 }
    ]
  },

  revenueByCategory: {
    x_axis: 'Category',
    y_axis: 'Revenue',
    data: [
      { Category: 'Smartphones', Revenue: 25000 },
      { Category: 'Laptops', Revenue: 22000 },
      { Category: 'Accessories', Revenue: 18000 },
      { Category: 'Tablets', Revenue: 15000 },
      { Category: 'Wearables', Revenue: 12000 },
      { Category: 'Audio', Revenue: 10000 },
      { Category: 'Gaming', Revenue: 8000 },
      { Category: 'Smart Home', Revenue: 6000 }
    ]
  },

  customerDemographics: {
    labels: ['18-24', '25-34', '35-44', '45-54', '55-64', '65+'],
    values: [15, 28, 32, 18, 5, 2],
    series: 'Age Distribution'
  },

  geographicSales: {
    x_axis: 'Region',
    y_axis: 'Sales',
    data: [
      { Region: 'North America', Sales: 45000 },
      { Region: 'Europe', Sales: 32000 },
      { Region: 'Asia Pacific', Sales: 28000 },
      { Region: 'Latin America', Sales: 15000 },
      { Region: 'Middle East', Sales: 8000 },
      { Region: 'Africa', Sales: 5000 }
    ]
  },

  paymentMethods: {
    labels: ['Credit Card', 'PayPal', 'Apple Pay', 'Google Pay', 'Bank Transfer', 'Cash on Delivery'],
    values: [45, 25, 15, 8, 5, 2],
    series: 'Payment Methods'
  },

  shippingPerformance: {
    x_axis: 'Method',
    y_axis: 'Orders',
    data: [
      { Method: 'Express (1-2 days)', Orders: 450 },
      { Method: 'Standard (3-5 days)', Orders: 680 },
      { Method: 'Economy (6-10 days)', Orders: 104 },
      { Method: 'Free Shipping', Orders: 320 }
    ]
  },

  satisfactionByCategory: {
    x_axis: 'Category',
    y_axis: 'Rating',
    data: [
      { Category: 'Electronics', Rating: 4.6 },
      { Category: 'Clothing', Rating: 4.2 },
      { Category: 'Home & Garden', Rating: 4.4 },
      { Category: 'Beauty & Health', Rating: 4.7 },
      { Category: 'Books & Media', Rating: 4.3 },
      { Category: 'Sports & Outdoors', Rating: 4.5 },
      { Category: 'Toys & Games', Rating: 4.8 },
      { Category: 'Automotive', Rating: 4.1 }
    ]
  },

  inventoryLevels: {
    x_axis: 'Product',
    y_axis: 'Stock',
    data: [
      { Product: 'iPhone 15 Pro', Stock: 125 },
      { Product: 'MacBook Air', Stock: 89 },
      { Product: 'AirPods Pro', Stock: 234 },
      { Product: 'iPad Air', Stock: 156 },
      { Product: 'Apple Watch', Stock: 198 },
      { Product: 'MacBook Pro', Stock: 67 },
      { Product: 'iMac', Stock: 45 },
      { Product: 'HomePod', Stock: 78 }
    ]
  },

  marketingChannels: {
    x_axis: 'Channel',
    y_axis: 'Revenue',
    data: [
      { Channel: 'Google Ads', Revenue: 28000 },
      { Channel: 'Facebook Ads', Revenue: 22000 },
      { Channel: 'Email Marketing', Revenue: 18000 },
      { Channel: 'Organic Search', Revenue: 25000 },
      { Channel: 'Social Media', Revenue: 12000 },
      { Channel: 'Affiliate', Revenue: 8000 },
      { Channel: 'Direct Traffic', Revenue: 15000 },
      { Channel: 'Referral', Revenue: 5000 }
    ]
  },

  customerLTV: {
    x_axis: 'Segment',
    y_axis: 'LTV',
    data: [
      { Segment: 'VIP Customers', LTV: 2500 },
      { Segment: 'Regular Customers', LTV: 850 },
      { Segment: 'New Customers', LTV: 320 },
      { Segment: 'At-Risk Customers', LTV: 180 },
      { Segment: 'Lapsed Customers', LTV: 95 }
    ]
  },

  orderStatus: {
    labels: ['Delivered', 'Shipped', 'Processing', 'Pending', 'Cancelled', 'Returned'],
    values: [65, 20, 10, 3, 1, 1],
    series: 'Order Status'
  },

  productRatings: {
    x_axis: 'Product',
    y_axis: 'Rating',
    data: [
      { Product: 'iPhone 15 Pro', Rating: 4.8 },
      { Product: 'MacBook Air', Rating: 4.7 },
      { Product: 'AirPods Pro', Rating: 4.6 },
      { Product: 'iPad Air', Rating: 4.5 },
      { Product: 'Apple Watch', Rating: 4.9 },
      { Product: 'MacBook Pro', Rating: 4.7 },
      { Product: 'iMac', Rating: 4.4 },
      { Product: 'HomePod', Rating: 4.3 }
    ]
  },

  dailySales: {
    x_axis: 'Date',
    y_axis: 'Sales',
    data: [
      { Date: 'Day 1', Sales: 4200 },
      { Date: 'Day 2', Sales: 3800 },
      { Date: 'Day 3', Sales: 4500 },
      { Date: 'Day 4', Sales: 5200 },
      { Date: 'Day 5', Sales: 4800 },
      { Date: 'Day 6', Sales: 6100 },
      { Date: 'Day 7', Sales: 5800 },
      { Date: 'Day 8', Sales: 4200 },
      { Date: 'Day 9', Sales: 3900 },
      { Date: 'Day 10', Sales: 4400 },
      { Date: 'Day 11', Sales: 5100 },
      { Date: 'Day 12', Sales: 4700 },
      { Date: 'Day 13', Sales: 5400 },
      { Date: 'Day 14', Sales: 6200 },
      { Date: 'Day 15', Sales: 5900 },
      { Date: 'Day 16', Sales: 4300 },
      { Date: 'Day 17', Sales: 4000 },
      { Date: 'Day 18', Sales: 4600 },
      { Date: 'Day 19', Sales: 5300 },
      { Date: 'Day 20', Sales: 4900 },
      { Date: 'Day 21', Sales: 5600 },
      { Date: 'Day 22', Sales: 6400 },
      { Date: 'Day 23', Sales: 6100 },
      { Date: 'Day 24', Sales: 4500 },
      { Date: 'Day 25', Sales: 4200 },
      { Date: 'Day 26', Sales: 4800 },
      { Date: 'Day 27', Sales: 5500 },
      { Date: 'Day 28', Sales: 5100 },
      { Date: 'Day 29', Sales: 5800 },
      { Date: 'Day 30', Sales: 6600 }
    ]
  },

  supportTickets: {
    x_axis: 'Category',
    y_axis: 'Tickets',
    data: [
      { Category: 'Technical Issues', Tickets: 45 },
      { Category: 'Shipping Problems', Tickets: 32 },
      { Category: 'Product Quality', Tickets: 28 },
      { Category: 'Payment Issues', Tickets: 15 },
      { Category: 'Returns & Refunds', Tickets: 22 },
      { Category: 'Account Issues', Tickets: 18 },
      { Category: 'General Inquiries', Tickets: 35 }
    ]
  },

  websitePerformance: {
    x_axis: 'Metric',
    y_axis: 'Value',
    data: [
      { Metric: 'Page Load Time', Value: 2.3 },
      { Metric: 'Bounce Rate', Value: 35 },
      { Metric: 'Session Duration', Value: 4.2 },
      { Metric: 'Pages per Session', Value: 3.8 },
      { Metric: 'Conversion Rate', Value: 2.4 },
      { Metric: 'Cart Abandonment', Value: 68.5 }
    ]
  }
};

// Build the comprehensive e-commerce widget list for createEcommerceDashboard
export const buildEcommerceWidgets = () => {
  const metrics = ecommerceStaticData.metrics;
  const revenueData = ecommerceStaticData.revenueTrend;
  const productsData = ecommerceStaticData.topProducts;
  const satisfactionData = ecommerceStaticData.customerSatisfaction;
  const ordersData = ecommerceStaticData.recentOrders;

  return [
    // Row 1 - Core Revenue Metrics
    {
      id: 'total-revenue',
      title: 'Total Revenue',
      chart_type: 'metric',
      position: { x: 0, y: 0 },
      size: { width: 280, height: 120 },
      data: { ...metrics.totalRevenue, title: 'Total Revenue' }
    },
    {
      id: 'total-orders',
      title: 'Total Orders',
      chart_type: 'metric',
      position: { x: 300, y: 0 },
      size: { width: 280, height: 120 },
      data: { ...metrics.totalOrders, title: 'Total Orders' }
    },
    {
      id: 'average-order-value',
      title: 'Average Order Value',
      chart_type: 'metric',
      position: { x: 600, y: 0 },
      size: { width: 280, height: 120 },
      data: { ...metrics.averageOrderValue, title: 'Average Order Value' }
    },
    {
      id: 'conversion-rate',
      title: 'Conversion Rate',
      chart_type: 'metric',
      position: { x: 900, y: 0 },
      size: { width: 280, height: 120 },
      data: { ...metrics.conversionRate, title: 'Conversion Rate' }
    },

    // Row 2 - Customer Metrics
    {
      id: 'total-customers',
      title: 'Total Customers',
      chart_type: 'metric',
      position: { x: 0, y: 140 },
      size: { width: 280, height: 120 },
      data: { ...metrics.totalCustomers, title: 'Total Customers' }
    },
    {
      id: 'repeat-customers',
      title: 'Repeat Customers',
      chart_type: 'metric',
      position: { x: 300, y: 140 },
      size: { width: 280, height: 120 },
      data: { ...metrics.repeatCustomers, title: 'Repeat Customers' }
    },
    {
      id: 'new-customers',
      title: 'New Customers',
      chart_type: 'metric',
      position: { x: 600, y: 140 },
      size: { width: 280, height: 120 },
      data: { ...metrics.newCustomers, title: 'New Customers' }
    },
    {
      id: 'customer-lifetime-value',
      title: 'Customer LTV',
      chart_type: 'metric',
      position: { x: 900, y: 140 },
      size: { width: 280, height: 120 },
      data: { ...metrics.customerLifetimeValue, title: 'Customer LTV' }
    },

    // Row 3 - Performance Metrics
    {
      id: 'cart-abandonment',
      title: 'Cart Abandonment',
      chart_type: 'metric',
      position: { x: 0, y: 280 },
      size: { width: 280, height: 120 },
      data: { ...metrics.cartAbandonment, title: 'Cart Abandonment' }
    },
    {
      id: 'return-rate',
      title: 'Return Rate',
      chart_type: 'metric',
      position: { x: 300, y: 280 },
      size: { width: 280, height: 120 },
      data: { ...metrics.returnRate, title: 'Return Rate' }
    },
    {
      id: 'inventory-turnover',
      title: 'Inventory Turnover',
      chart_type: 'metric',
      position: { x: 600, y: 280 },
      size: { width: 280, height: 120 },
      data: { ...metrics.inventoryTurnover, title: 'Inventory Turnover' }
    },
    {
      id: 'profit-margin',
      title: 'Profit Margin',
      chart_type: 'metric',
      position: { x: 900, y: 280 },
      size: { width: 280, height: 120 },
      data: { ...metrics.profitMargin, title: 'Profit Margin' }
    },

    // Row 4 - Operational Metrics
    {
      id: 'shipping-cost',
      title: 'Shipping Cost',
      chart_type: 'metric',
      position: { x: 0, y: 420 },
      size: { width: 280, height: 120 },
      data: { ...metrics.shippingCost, title: 'Shipping Cost' }
    },
    {
      id: 'marketing-spend',
      title: 'Marketing Spend',
      chart_type: 'metric',
      position: { x: 300, y: 420 },
      size: { width: 280, height: 120 },
      data: { ...metrics.marketingSpend, title: 'Marketing Spend' }
    },
    {
      id: 'customer-support',
      title: 'Customer Support',
      chart_type: 'metric',
      position: { x: 600, y: 420 },
      size: { width: 280, height: 120 },
      data: { ...metrics.customerSupport, title: 'Customer Support' }
    },
    {
      id: 'order-fulfillment',
      title: 'Order Fulfillment',
      chart_type: 'metric',
      position: { x: 900, y: 420 },
      size: { width: 280, height: 120 },
      data: { ...metrics.orderFulfillment, title: 'Order Fulfillment' }
    },

    // Row 5 - Digital Metrics
    {
      id: 'website-traffic',
      title: 'Website Traffic',
      chart_type: 'metric',
      position: { x: 0, y: 560 },
      size: { width: 280, height: 120 },
      data: { ...metrics.websiteTraffic, title: 'Website Traffic' }
    },
    {
      id: 'mobile-traffic',
      title: 'Mobile Traffic',
      chart_type: 'metric',
      position: { x: 300, y: 560 },
      size: { width: 280, height: 120 },
      data: { ...metrics.mobileTraffic, title: 'Mobile Traffic' }
    },
    {
      id: 'email-open-rate',
      title: 'Email Open Rate',
      chart_type: 'metric',
      position: { x: 600, y: 560 },
      size: { width: 280, height: 120 },
      data: { ...metrics.emailOpenRate, title: 'Email Open Rate' }
    },
    {
      id: 'social-engagement',
      title: 'Social Engagement',
      chart_type: 'metric',
      position: { x: 900, y: 560 },
      size: { width: 280, height: 120 },
      data: { ...metrics.socialEngagement, title: 'Social Engagement' }
    },

    // Row 6 - Major Charts
    {
      id: 'revenue-trend',
      title: 'Revenue Trend (12 Months)',
      chart_type: 'line',
      position: { x: 0, y: 700 },
      size: { width: 600, height: 300 },
      data: revenueData
    },
    {
      id: 'daily-sales',
      title: 'Daily Sales (Last 30 Days)',
      chart_type: 'area',
      position: { x: 620, y: 700 },
      size: { width: 560, height: 300 },
      data: ecommerceChartData.dailySales
    },

    // Row 7 - Product & Category Analysis
    {
      id: 'top-products',
      title: 'Top Products by Sales',
      chart_type: 'bar',
      position: { x: 0, y: 1020 },
      size: { width: 400, height: 300 },
      data: productsData
    },
    {
      id: 'top-categories',
      title: 'Top Categories by Revenue',
      chart_type: 'bar',
      position: { x: 420, y: 1020 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.topCategories
    },
    {
      id: 'revenue-by-category',
      title: 'Revenue by Product Category',
      chart_type: 'pie',
      position: { x: 840, y: 1020 },
      size: { width: 340, height: 300 },
      data: ecommerceChartData.revenueByCategory
    },

    // Row 8 - Customer Analysis
    {
      id: 'customer-demographics',
      title: 'Customer Demographics',
      chart_type: 'pie',
      position: { x: 0, y: 1340 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.customerDemographics
    },
    {
      id: 'customer-ltv',
      title: 'Customer LTV by Segment',
      chart_type: 'bar',
      position: { x: 420, y: 1340 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.customerLTV
    },
    {
      id: 'customer-satisfaction',
      title: 'Customer Satisfaction Score',
      chart_type: 'gauge',
      position: { x: 840, y: 1340 },
      size: { width: 340, height: 300 },
      data: satisfactionData
    },

    // Row 9 - Geographic & Payment Analysis
    {
      id: 'geographic-sales',
      title: 'Geographic Sales Distribution',
      chart_type: 'bar',
      position: { x: 0, y: 1660 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.geographicSales
    },
    {
      id: 'payment-methods',
      title: 'Payment Methods Distribution',
      chart_type: 'doughnut',
      position: { x: 420, y: 1660 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.paymentMethods
    },
    {
      id: 'order-status',
      title: 'Order Status Distribution',
      chart_type: 'pie',
      position: { x: 840, y: 1660 },
      size: { width: 340, height: 300 },
      data: ecommerceChartData.orderStatus
    },

    // Row 10 - Marketing & Performance
    {
      id: 'marketing-channels',
      title: 'Marketing Channel Performance',
      chart_type: 'bar',
      position: { x: 0, y: 1980 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.marketingChannels
    },
    {
      id: 'traffic-sources',
      title: 'Traffic Sources',
      chart_type: 'doughnut',
      position: { x: 420, y: 1980 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.trafficSources
    },
    {
      id: 'mobile-vs-desktop',
      title: 'Sales by Device Type',
      chart_type: 'bar',
      position: { x: 840, y: 1980 },
      size: { width: 340, height: 300 },
      data: ecommerceChartData.mobileVsDesktop
    },

    // Row 11 - Operational Analysis
    {
      id: 'shipping-performance',
      title: 'Shipping Performance',
      chart_type: 'bar',
      position: { x: 0, y: 2300 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.shippingPerformance
    },
    {
      id: 'inventory-levels',
      title: 'Inventory Levels',
      chart_type: 'bar',
      position: { x: 420, y: 2300 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.inventoryLevels
    },
    {
      id: 'support-tickets',
      title: 'Customer Support Tickets',
      chart_type: 'bar',
      position: { x: 840, y: 2300 },
      size: { width: 340, height: 300 },
      data: ecommerceChartData.supportTickets
    },

    // Row 12 - Quality & Performance
    {
      id: 'satisfaction-by-category',
      title: 'Customer Satisfaction by Category',
      chart_type: 'bar',
      position: { x: 0, y: 2620 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.satisfactionByCategory
    },
    {
      id: 'product-ratings',
      title: 'Product Performance by Rating',
      chart_type: 'bar',
      position: { x: 420, y: 2620 },
      size: { width: 400, height: 300 },
      data: ecommerceChartData.productRatings
    },
    {
      id: 'website-performance',
      title: 'Website Performance Metrics',
      chart_type: 'bar',
      position: { x: 840, y: 2620 },
      size: { width: 340, height: 300 },
      data: ecommerceChartData.websitePerformance
    },

    // Row 13 - Seasonal & Retention
    {
      id: 'seasonal-trends',
      title: 'Seasonal Sales Trends',
      chart_type: 'line',
      position: { x: 0, y: 2940 },
      size: { width: 600, height: 300 },
      data: ecommerceChartData.seasonalTrends
    },
    {
      id: 'customer-retention',
      title: 'Customer Retention Rate',
      chart_type: 'area',
      position: { x: 620, y: 2940 },
      size: { width: 560, height: 300 },
      data: ecommerceChartData.customerRetention
    },

    // Row 14 - Tables
    {
      id: 'recent-orders',
      title: 'Recent Orders',
      chart_type: 'table',
      position: { x: 0, y: 3260 },
      size: { width: 1180, height: 300 },
      data: ordersData
    }
  ];
};
