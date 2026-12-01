import React from 'react';
import { Plus } from 'lucide-react';

const ProjectsSection = () => (
  <div className="mt-8">
    <h3 className="text-sm font-medium text-gray-500 mb-3">Projects</h3>
    <div className="space-y-2">
      
      <button className="w-full flex items-center space-x-2 p-2 text-gray-700 hover:bg-gray-100 rounded-lg">
        <Plus size={16} />
        <span>New Project</span>
      </button>
    </div>
  </div>
);

export default ProjectsSection; 