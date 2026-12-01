import React, { useState } from 'react';
import { Settings, Palette, Type, Square, Eye, EyeOff } from 'lucide-react';

const WidgetConfigPanel = ({ 
  widget, 
  onUpdateWidget, 
  onClose,
  widgetSizes 
}) => {
  const [activeTab, setActiveTab] = useState('general');
  const [config, setConfig] = useState({
    title: widget.title,
    sizePreset: widget.sizePreset,
    showHeader: true,
    showBorder: true,
    backgroundColor: '#ffffff',
    textColor: '#374151',
    fontSize: 'medium'
  });

  const handleSave = () => {
    onUpdateWidget(widget.id, config);
    onClose();
  };

  const handleReset = () => {
    setConfig({
      title: widget.chart.prompt.length > 30 ? `${widget.chart.prompt.substring(0, 30)}...` : widget.chart.prompt,
      sizePreset: 'medium',
      showHeader: true,
      showBorder: true,
      backgroundColor: '#ffffff',
      textColor: '#374151',
      fontSize: 'medium'
    });
  };

  const tabs = [
    { id: 'general', label: 'General', icon: Settings },
    { id: 'appearance', label: 'Appearance', icon: Palette },
    { id: 'layout', label: 'Layout', icon: Square }
  ];

  const fontSizeOptions = [
    { value: 'small', label: 'Small' },
    { value: 'medium', label: 'Medium' },
    { value: 'large', label: 'Large' }
  ];

  const colorPresets = [
    { name: 'Default', bg: '#ffffff', text: '#374151' },
    { name: 'Dark', bg: '#1f2937', text: '#f9fafb' },
    { name: 'Blue', bg: '#eff6ff', text: '#1e40af' },
    { name: 'Green', bg: '#f0fdf4', text: '#166534' },
    { name: 'Purple', bg: '#faf5ff', text: '#7c3aed' }
  ];

  return (
    <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50">
      <div className="bg-white rounded-lg shadow-xl w-full max-w-2xl max-h-[90vh] overflow-hidden">
        {/* Header */}
        <div className="flex items-center justify-between p-4 border-b border-gray-200">
          <h2 className="text-lg font-semibold text-gray-800">Widget Configuration</h2>
          <button
            onClick={onClose}
            className="text-gray-400 hover:text-gray-600 transition-colors"
          >
            <svg className="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>

        {/* Tabs */}
        <div className="flex border-b border-gray-200">
          {tabs.map((tab) => {
            const Icon = tab.icon;
            return (
              <button
                key={tab.id}
                onClick={() => setActiveTab(tab.id)}
                className={`flex items-center gap-2 px-4 py-3 text-sm font-medium transition-colors ${
                  activeTab === tab.id
                    ? 'text-blue-600 border-b-2 border-blue-600'
                    : 'text-gray-500 hover:text-gray-700'
                }`}
              >
                <Icon className="w-4 h-4" />
                {tab.label}
              </button>
            );
          })}
        </div>

        {/* Content */}
        <div className="p-6 overflow-y-auto max-h-[60vh]">
          {activeTab === 'general' && (
            <div className="space-y-4">
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-2">
                  Widget Title
                </label>
                <input
                  type="text"
                  value={config.title}
                  onChange={(e) => setConfig({ ...config, title: e.target.value })}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                  placeholder="Enter widget title"
                />
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-2">
                  Size Preset
                </label>
                <div className="grid grid-cols-3 gap-2">
                  {Object.entries(widgetSizes).map(([size, dimensions]) => (
                    <button
                      key={size}
                      onClick={() => setConfig({ ...config, sizePreset: size })}
                      className={`p-3 border rounded-md text-sm font-medium transition-colors ${
                        config.sizePreset === size
                          ? 'bg-blue-600 text-white border-blue-600'
                          : 'bg-gray-50 text-gray-700 border-gray-200 hover:bg-gray-100'
                      }`}
                    >
                      <div className="text-xs mb-1">{size.charAt(0).toUpperCase() + size.slice(1)}</div>
                      <div className="text-xs opacity-75">
                        {dimensions.width} × {dimensions.height}
                      </div>
                    </button>
                  ))}
                </div>
              </div>

              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <Eye className="w-4 h-4 text-gray-500" />
                  <span className="text-sm font-medium text-gray-700">Show Header</span>
                </div>
                <button
                  onClick={() => setConfig({ ...config, showHeader: !config.showHeader })}
                  className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${
                    config.showHeader ? 'bg-blue-600' : 'bg-gray-200'
                  }`}
                >
                  <span
                    className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                      config.showHeader ? 'translate-x-6' : 'translate-x-1'
                    }`}
                  />
                </button>
              </div>
            </div>
          )}

          {activeTab === 'appearance' && (
            <div className="space-y-4">
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-2">
                  Color Presets
                </label>
                <div className="grid grid-cols-2 gap-2">
                  {colorPresets.map((preset) => (
                    <button
                      key={preset.name}
                      onClick={() => setConfig({ 
                        ...config, 
                        backgroundColor: preset.bg, 
                        textColor: preset.text 
                      })}
                      className="p-3 border rounded-md text-sm font-medium transition-colors hover:border-blue-500"
                      style={{ 
                        backgroundColor: preset.bg, 
                        color: preset.text,
                        borderColor: config.backgroundColor === preset.bg ? '#3b82f6' : '#e5e7eb'
                      }}
                    >
                      {preset.name}
                    </button>
                  ))}
                </div>
              </div>

              <div className="grid grid-cols-2 gap-4">
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-2">
                    Background Color
                  </label>
                  <input
                    type="color"
                    value={config.backgroundColor}
                    onChange={(e) => setConfig({ ...config, backgroundColor: e.target.value })}
                    className="w-full h-10 border border-gray-300 rounded-md cursor-pointer"
                  />
                </div>
                <div>
                  <label className="block text-sm font-medium text-gray-700 mb-2">
                    Text Color
                  </label>
                  <input
                    type="color"
                    value={config.textColor}
                    onChange={(e) => setConfig({ ...config, textColor: e.target.value })}
                    className="w-full h-10 border border-gray-300 rounded-md cursor-pointer"
                  />
                </div>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-2">
                  Font Size
                </label>
                <select
                  value={config.fontSize}
                  onChange={(e) => setConfig({ ...config, fontSize: e.target.value })}
                  className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                >
                  {fontSizeOptions.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <Square className="w-4 h-4 text-gray-500" />
                  <span className="text-sm font-medium text-gray-700">Show Border</span>
                </div>
                <button
                  onClick={() => setConfig({ ...config, showBorder: !config.showBorder })}
                  className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors ${
                    config.showBorder ? 'bg-blue-600' : 'bg-gray-200'
                  }`}
                >
                  <span
                    className={`inline-block h-4 w-4 transform rounded-full bg-white transition-transform ${
                      config.showBorder ? 'translate-x-6' : 'translate-x-1'
                    }`}
                  />
                </button>
              </div>
            </div>
          )}

          {activeTab === 'layout' && (
            <div className="space-y-4">
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-2">
                  Custom Size
                </label>
                <div className="grid grid-cols-2 gap-4">
                  <div>
                    <label className="block text-xs text-gray-500 mb-1">Width (px)</label>
                    <input
                      type="number"
                      value={widgetSizes[config.sizePreset].width}
                      onChange={(e) => {
                        const newSize = { ...widgetSizes[config.sizePreset], width: parseInt(e.target.value) };
                        setConfig({ ...config, customSize: newSize });
                      }}
                      className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                      min="200"
                      max="800"
                    />
                  </div>
                  <div>
                    <label className="block text-xs text-gray-500 mb-1">Height (px)</label>
                    <input
                      type="number"
                      value={widgetSizes[config.sizePreset].height}
                      onChange={(e) => {
                        const newSize = { ...widgetSizes[config.sizePreset], height: parseInt(e.target.value) };
                        setConfig({ ...config, customSize: newSize });
                      }}
                      className="w-full px-3 py-2 border border-gray-300 rounded-md focus:outline-none focus:ring-2 focus:ring-blue-500"
                      min="150"
                      max="600"
                    />
                  </div>
                </div>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-2">
                  Position
                </label>
                <div className="grid grid-cols-2 gap-4">
                  <div>
                    <label className="block text-xs text-gray-500 mb-1">X Position</label>
                    <input
                      type="number"
                      value={widget.position.x}
                      readOnly
                      className="w-full px-3 py-2 border border-gray-300 rounded-md bg-gray-50"
                    />
                  </div>
                  <div>
                    <label className="block text-xs text-gray-500 mb-1">Y Position</label>
                    <input
                      type="number"
                      value={widget.position.y}
                      readOnly
                      className="w-full px-3 py-2 border border-gray-300 rounded-md bg-gray-50"
                    />
                  </div>
                </div>
                <p className="text-xs text-gray-500 mt-1">
                  Drag the widget to change position
                </p>
              </div>
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex items-center justify-between p-4 border-t border-gray-200 bg-gray-50">
          <button
            onClick={handleReset}
            className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-md hover:bg-gray-50 transition-colors"
          >
            Reset to Default
          </button>
          <div className="flex gap-2">
            <button
              onClick={onClose}
              className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-md hover:bg-gray-50 transition-colors"
            >
              Cancel
            </button>
            <button
              onClick={handleSave}
              className="px-4 py-2 text-sm font-medium text-white bg-blue-600 border border-blue-600 rounded-md hover:bg-blue-700 transition-colors"
            >
              Save Changes
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default WidgetConfigPanel; 