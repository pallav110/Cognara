import React, { useState } from 'react';

const SQLEditor = ({ onQueryChange }) => {
  const [query, setQuery] = useState(`SELECT *
FROM demo_daily_orders;`);

  const handleQueryChange = (e) => {
    const newQuery = e.target.value;
    setQuery(newQuery);
    if (onQueryChange) {
      onQueryChange(newQuery);
    }
  };

  return (
    <div className="bg-gray-900 text-white p-4 rounded-lg font-mono text-sm mb-4" style={{minHeight: '200px'}}>
      <textarea
        value={query}
        onChange={handleQueryChange}
        className="w-full h-full bg-transparent text-white font-mono text-sm resize-none border-none outline-none"
        style={{minHeight: '180px'}}
        placeholder="Enter your SQL query here..."
        spellCheck="false"
      />
    </div>
  );
};

export default SQLEditor; 