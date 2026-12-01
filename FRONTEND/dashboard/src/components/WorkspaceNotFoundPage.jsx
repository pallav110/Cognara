import React from 'react';

const WorkspaceNotFoundPage = () => {
  return (
    <div className="min-h-screen bg-gray-100 flex items-center justify-center px-4">
      <div className="max-w-xl w-full bg-white rounded-lg shadow-lg p-8 text-center">
        <p className="text-sm font-semibold text-red-600 mb-2">404</p>
        <h1 className="text-2xl font-bold text-gray-900 mb-3">Workspace Not Found</h1>
        <p className="text-gray-600">
          We could not find a workspace for this address. Please check your subdomain or email and try again.
        </p>
      </div>
    </div>
  );
};

export default WorkspaceNotFoundPage;
