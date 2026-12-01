import React from 'react';
import { Star, TrendingUp, TrendingDown, Eye } from 'lucide-react';

const TopPerformingProductsTable = ({ isDashboard = false }) => {
  // Sample data matching the image structure
  const productsData = [  
      {
        sku: 'SKU-010',
        category: 'Apparel',
        categoryGrowth: '+11.4%',
        categoryColor: 'text-green-600',
        name: 'T-shirt',
        rating: 4.6,
        stockLevel: 'Stock: 220',
        conversionRate: 'Conv: 9.1%',
        revenue: '$112,900',
        units: 560,
        unitsText: '560 units sold',
        growth: '+11.4%',
        growthColor: 'text-green-600'
      },
      {
        sku: 'SKU-011',
        category: 'Apparel',
        categoryGrowth: '+8.7%',
        categoryColor: 'text-green-600',
        name: 'PUMA Tshirt',
        rating: 4.7,
        stockLevel: 'Stock: 180',
        conversionRate: 'Conv: 10.5%',
        revenue: '$92,597',
        units: 430,
        unitsText: '430 units sold',
        growth: '+8.7%',
        growthColor: 'text-green-600'
      },
      {
        sku: 'SKU-012',
        category: 'Miscellaneous',
        categoryGrowth: '-5.2%',
        categoryColor: 'text-red-600',
        name: 'new product',
        rating: 4.3,
        stockLevel: 'Stock: 150',
        conversionRate: 'Conv: 6.8%',
        revenue: '$41,000',
        units: 205,
        unitsText: '205 units sold',
        growth: '-5.2%',
        growthColor: 'text-red-600'
      },
      {
        sku: 'SKU-013',
        category: 'Fashion',
        categoryGrowth: '+4.9%',
        categoryColor: 'text-green-600',
        name: 'Preston Carson',
        rating: 4.5,
        stockLevel: 'Stock: 95',
        conversionRate: 'Conv: 7.3%',
        revenue: '$39,739',
        units: 190,
        unitsText: '190 units sold',
        growth: '+4.9%',
        growthColor: 'text-green-600'
      },
      {
        sku: 'SKU-014',
        category: 'Beauty',
        categoryGrowth: '-3.1%',
        categoryColor: 'text-red-600',
        name: 'beauty',
        rating: 4.2,
        stockLevel: 'Stock: 120',
        conversionRate: 'Conv: 5.6%',
        revenue: '$12,300',
        units: 95,
        unitsText: '95 units sold',
        growth: '-3.1%',
        growthColor: 'text-red-600'
      }
  ];

  const renderStars = (rating) => {
    const fullStars = Math.floor(rating);
    const hasHalfStar = rating % 1 !== 0;
    const stars = [];

    for (let i = 0; i < fullStars; i++) {
      stars.push(
        <Star key={i} className="w-3 h-3 fill-yellow-400 text-yellow-400" />
      );
    }

    if (hasHalfStar) {
      stars.push(
        <Star key="half" className="w-3 h-3 fill-yellow-400 text-yellow-400 opacity-50" />
      );
    }

    const emptyStars = 5 - Math.ceil(rating);
    for (let i = 0; i < emptyStars; i++) {
      stars.push(
        <Star key={`empty-${i}`} className="w-3 h-3 text-gray-300" />
      );
    }

    return stars;
  };

  return (
    <div className="bg-white rounded-lg h-full flex flex-col">
      {/* Header */}
      <div className=" flex-shrink-0">
        <div className="flex items-center justify-end">
          <button className="flex items-center space-x-2 px-3 py-2 rounded-lg transition-colors text-sm bg-gray-200 text-gray-700 hover:bg-gray-300 absolute top-[6px] right-[50px]">
            <span>View All SKUs</span>
            <Eye className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Table Content */}
      <div className="flex-1 overflow-hidden">
        <div className="space-y-4 h-full overflow-y-auto">
          {productsData.map((product, index) => (
            <div key={product.sku} className="border border-gray-200 rounded-lg p-4 hover:bg-gray-50 transition-colors">
              {/* Product Header */}
              <div className="flex items-start justify-between mb-3">
                <div className="flex-1">
                  <div className="flex items-center gap-2 mb-1">
                    <span className="text-xs font-medium text-gray-500 bg-gray-100 px-2 py-1 rounded">
                      {product.sku}
                    </span>
                    <span className="text-xs font-medium text-gray-600">
                      {product.category}
                    </span>
                    <span className={`text-xs font-medium ${product.categoryColor}`}>
                      {product.categoryGrowth}
                    </span>
                  </div>
                  <h4 className="font-medium text-foreground mb-1">
                    {product.name}
                  </h4>
                  
                  {/* Rating */}
                  <div className="flex items-center gap-1 mb-2 text-xs">
                    <div className="flex gap-4">
                    <div className="flex items-center gap-0.5">
                      {renderStars(product.rating)}     <span className="text-xs text-gray-600 ml-1">
                    {product.rating} rating
                    </span>
                    </div>
                   
                    <div>{product.stockLevel}</div>
                    <div>{product.conversionRate}</div>
                    </div>
                    
                  
              
                  </div>
                </div>

                {/* Revenue (Large) */}
                <div className="text-right">
                  <div className="text-xl font-bold text-gray-900">
                    {product.revenue}
                  </div>
                  <div className="text-xs text-gray-500">
                    {product.unitsText}
                  </div>
                </div>
              </div>

              {/* Metrics Row */}
              <div className="grid grid-cols-4 gap-4 text-xs border-t border-gray-200 pt-3">
                <div></div>
                <div>
                  <div className="text-gray-500 mb-1">$ Revenue</div>
                  <div className="font-medium text-gray-900">{product.revenue}</div>
                </div>
                <div>
                  <div className="text-gray-500 mb-1">Units</div>
                  <div className="font-medium text-gray-900">{product.units}</div>
                </div>
                <div>
                  <div className="text-gray-500 mb-1">Growth</div>
                  <div className={`font-medium ${product.growthColor} flex items-center gap-1`}>
                    {product.growth.startsWith('+') ? (
                      <TrendingUp className="w-3 h-3" />
                    ) : (
                      <TrendingDown className="w-3 h-3" />
                    )}
                    {product.growth}
                  </div>
                </div>
               
              </div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};

export default TopPerformingProductsTable;
