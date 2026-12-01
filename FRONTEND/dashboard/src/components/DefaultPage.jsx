import React from 'react';

const DefaultPage = ({ title = "Coming Soon" }) => (
  <div className="flex-1 p-8">
    <div className="text-center">
      <h2 className="text-2xl font-bold text-gray-800 mb-4">{title}</h2>
      <p className="text-gray-600">This section is under development.</p>
    </div>
  </div>
);

export default DefaultPage; 