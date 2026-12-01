import React, { useState, useEffect, useRef } from 'react';
import { 
  ChevronRight, 
  Send, 
  Loader2, 
  Database, 
  ChevronDown, 
  RefreshCw, 
  ArrowLeft, 
  Check, 
  X,
  Sparkles,
  BarChart3,
  MessageSquare,
  Zap
} from 'lucide-react';
import allySvg from '../assets/images/new_ally.png';
import ChartRenderer from './ChartRenderer';
import { formatRelativeTime } from '../utils/timeFormatter';
import { 
  useChartAIAssistMutation
} from '../store/api/connectionsApi';
import { resolveUserAvatar } from '../utils/userAvatar';

const getCompanyAvatarSrc = () => {
  try {
    const raw = localStorage.getItem('user');
    const parsed = raw ? JSON.parse(raw) : null;
    const user = parsed?.user || parsed;
    const roles = Array.isArray(user?.roles) ? user.roles : [];
    const isSuperadmin = roles.some((r) => String(r || '').trim().toLowerCase() === 'superadmin');
    if (isSuperadmin) return '/proactive.png';
    return resolveUserAvatar(user, '/proactive.png');
  } catch (_) {
    return '/proactive.png';
  }
};

const ChartEditInterface = ({ 
  chartToEdit, 
  onClose, 
  onChartReplaced,
  dashboardId // Optional: for saving chat history to dashboard context
}) => {
  const userAvatarSrc = getCompanyAvatarSrc();
  const [messages, setMessages] = useState([]);
  const [inputValue, setInputValue] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [notification, setNotification] = useState(null);
  const [newChartData, setNewChartData] = useState(null);
  const [showReplaceOption, setShowReplaceOption] = useState(false);
  const [isInitialized, setIsInitialized] = useState(false);
  const [currentChartData, setCurrentChartData] = useState(chartToEdit); // Track current chart state
  const messagesEndRef = useRef(null);

  // RTK Query hooks
  const [chartAIAssist, { isLoading: isQuerying }] = useChartAIAssistMutation();

  const scrollToBottom = () => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  };

  useEffect(() => {
    scrollToBottom();
  }, [messages]);

  // Initialize with the original query
  useEffect(() => {
    if (chartToEdit && !isInitialized) {
      console.log('ChartEditInterface: chartToEdit data structure:', chartToEdit);
      setInputValue(chartToEdit.prompt || '');
      setMessages([
        {
          id: 1,
          type: 'assistant',
          content: `I'm ready to help you edit your chart: "${chartToEdit.prompt || chartToEdit.title || 'Untitled Chart'}". 

What would you like to modify? You can:
• Change the chart type (bar, line, pie, etc.)
• Adjust the data filters or grouping
• Modify the time range or aggregation
• Update axis labels or formatting
• Add or remove data series


Just describe what you'd like to change!`,
          timestamp: new Date()
        }
      ]);
      setIsInitialized(true);
    }
  }, [chartToEdit, isInitialized]);

  // Reset state when chartToEdit changes
  useEffect(() => {
    if (chartToEdit) {
      setIsInitialized(false);
      setNewChartData(null);
      setShowReplaceOption(false);
      setNotification(null);
      setMessages([]);
    }
  }, [chartToEdit]);

  const handleSendMessage = async () => {
    if (!inputValue.trim() || isLoading || isQuerying) {
      return;
    }
    
    const userMessage = {
      id: Date.now(),
      type: 'user',
      content: inputValue,
      timestamp: new Date()
    };

    setMessages(prev => [...prev, userMessage]);
    const currentInput = inputValue;
    setInputValue('');
    setIsLoading(true);

    try {
      // Get chart ID from chartToEdit
      const chartId = chartToEdit.id || chartToEdit.chart_id;
      
      if (!chartId) {
        const errorMessage = {
          id: Date.now() + 1,
          type: 'assistant',
          content: 'Chart ID not found. Unable to process your request.',
          timestamp: new Date()
        };
        setMessages(prev => [...prev, errorMessage]);
        return;
      }
      
      // Add a loading message to show progress
      const loadingMessage = {
        id: Date.now() + 0.5,
        type: 'assistant',
        content: 'Processing your request... This may take a moment.',
        timestamp: new Date(),
        isLoading: true
      };
      setMessages(prev => [...prev, loadingMessage]);
      
      // Call the new chart AI assist endpoint
      const result = await chartAIAssist({
        chartId: chartId,
        prompt: currentInput,
        dashboardId: dashboardId // Optional: for chat history context
      }).unwrap();
      
      // Remove the loading message
      setMessages(prev => prev.filter(msg => !msg.isLoading));
      
      console.log('ChartEditInterface: Got result:', result);

      // Handle different response types from backend
      if (result.response_type === 'chart_update' && result.updated_chart_data) {
        // Chart was successfully updated
        const updatedChart = result.updated_chart_data;
        const chartData = {
          plot_type: updatedChart.chart_type,
          data: updatedChart.chart_data?.data || [],
          x_axis: updatedChart.chart_data?.x_axis_label || updatedChart.chart_data?.x_axis,
          y_axis: updatedChart.chart_data?.y_axis_label || updatedChart.chart_data?.y_axis,
          title: updatedChart.title,
          sql_query: updatedChart.sql_query
        };
        
        // Update the current chart data to show the new version immediately
        setCurrentChartData({
          ...currentChartData,
          chart_type: updatedChart.chart_type,
          chart_data: updatedChart.chart_data,
          title: updatedChart.title,
          sql_query: updatedChart.sql_query
        });
        
        setNewChartData(chartData);
        setShowReplaceOption(true);
        
        const botMessage = {
          id: Date.now() + 1,
          type: 'assistant',
          content: result.content || `Perfect! I've updated your chart based on your request. You can see the preview on the right side.\n\nThe chart has been modified successfully. Would you like to apply these changes?`,
          timestamp: new Date(),
          chartData: chartData,
          updatedChartData: updatedChart // Store full updated chart data
        };
        
        setMessages(prev => [...prev, botMessage]);
      } else if (result.response_type === 'clarification') {
        // AI needs clarification from user
        const botMessage = {
          id: Date.now() + 1,
          type: 'assistant',
          content: result.content,
          timestamp: new Date()
        };
        
        setMessages(prev => [...prev, botMessage]);
      } else if (result.response_type === 'answer') {
        // AI provided an answer without chart update
        const botMessage = {
          id: Date.now() + 1,
          type: 'assistant',
          content: result.content,
          timestamp: new Date()
        };
        
        setMessages(prev => [...prev, botMessage]);
      } else if (result.response_type === 'error') {
        // Error occurred
        const botMessage = {
          id: Date.now() + 1,
          type: 'assistant',
          content: result.content || 'An error occurred while processing your request.',
          timestamp: new Date()
        };
        
        setMessages(prev => [...prev, botMessage]);
      } else {
        // Fallback for unexpected response format
        const botMessage = {
          id: Date.now() + 1,
          type: 'assistant',
          content: result.content || "I couldn't process that request. Could you try rephrasing?",
          timestamp: new Date()
        };
        
        setMessages(prev => [...prev, botMessage]);
      }
    } catch (error) {
      console.error('Error sending message:', error);
      let errorContent = "I encountered an issue processing your request. Please try again.";
      
      if (error.status === 'TIMEOUT_ERROR' || error.error === 'AbortError: signal is aborted without reason') {
        errorContent = "The request took longer than expected. The backend is processing your query - please try again in a moment.";
      } else if (error.status === 'FETCH_ERROR') {
        errorContent = "Network connection issue. Please check your connection and try again.";
      } else if (error.data?.detail) {
        errorContent = `Error: ${error.data.detail}`;
      }
      
      const errorMessage = {
        id: Date.now() + 1,
        type: 'assistant',
        content: errorContent,
        timestamp: new Date()
      };
      setMessages(prev => [...prev, errorMessage]);
    } finally {
      setIsLoading(false);
    }
  };

  const handleReplaceChart = async () => {
    if (!newChartData) return;

    try {
      // Find the message with updated chart data
      const lastBotMessage = messages.filter(m => m.type === 'assistant' && m.updatedChartData).pop();
      
      if (lastBotMessage?.updatedChartData) {
        // Chart was already updated on backend, just notify parent component
        const updatedChart = lastBotMessage.updatedChartData;
        
        onChartReplaced(updatedChart);
        
        setNotification({
          type: 'success',
          message: 'Chart updated successfully!'
        });
        
        setTimeout(() => {
          onClose();
        }, 1500);
      } else {
        setNotification({
          type: 'error',
          message: 'No updated chart data found. Please try again.'
        });
      }
    } catch (error) {
      console.error('Error replacing chart:', error);
      setNotification({
        type: 'error',
        message: 'Failed to update chart. Please try again.'
      });
    }
  };

  const handleCancelReplace = () => {
    setNewChartData(null);
    setShowReplaceOption(false);
    // Remove the last bot message that contained chart data
    setMessages(prev => prev.filter(msg => !msg.chartData));
  };

  const handleKeyPress = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSendMessage();
    }
  };

  // Auto-hide notifications
  useEffect(() => {
    if (notification) {
      const timer = setTimeout(() => {
        setNotification(null);
      }, 4000);
      return () => clearTimeout(timer);
    }
  }, [notification]);

  return (
    <div className="h-full flex flex-col bg-gray-50">
      {/* Modern Header */}
      <div className="bg-white border-b border-gray-200 shadow-sm">
        <div className="flex items-center justify-between p-4">
          <div className="flex items-center gap-3">
            <button
              onClick={onClose}
              className="p-2 hover:bg-gray-100 rounded-lg transition-colors group"
              title="Back to dashboard"
            >
              <ArrowLeft className="w-5 h-5 text-gray-600 group-hover:text-gray-900" />
            </button>
            <div className="flex items-center gap-3">
              <div className="p-2 bg-blue-100 rounded-lg">
                <BarChart3 className="w-5 h-5 text-blue-600" />
              </div>
              <div>
                <h2 className="text-lg font-semibold text-gray-900">
                  Edit Chart
                </h2>
                <p className="text-sm text-gray-500 truncate max-w-md">
                  {chartToEdit?.prompt || 'Untitled Chart'}
                </p>
              </div>
            </div>
          </div>
          
          {/* Replace Option */}
          {showReplaceOption && (
            <div className="flex items-center gap-3 bg-green-50 px-4 py-2 rounded-lg border border-green-200">
              <div className="flex items-center gap-2 text-green-700">
                <Sparkles className="w-4 h-4" />
                <span className="text-sm font-medium">New chart ready!</span>
              </div>
              <div className="flex items-center gap-2">
                <button
                  onClick={handleCancelReplace}
                  className="flex items-center gap-1 px-3 py-1.5 text-gray-600 hover:text-gray-800 hover:bg-white rounded-md transition-colors text-sm"
                >
                  <X className="w-3 h-3" />
                  Cancel
                </button>
                <button
                  onClick={handleReplaceChart}
                  className="flex items-center gap-1 px-3 py-1.5 bg-green-600 text-white rounded-md text-sm hover:bg-green-700 disabled:opacity-50 transition-colors"
                >
                  <Check className="w-3 h-3" />
                  Apply Changes
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Main Content - Split View */}
      <div className="flex-1 flex overflow-hidden">
        {/* Left Side - Chat Interface */}
        <div className="w-1/2 flex flex-col bg-white border-r border-gray-200">
          {/* Chat Header */}
          <div className="p-4 border-b border-gray-100 bg-gray-50">
            <div className="flex items-center gap-2 text-sm text-gray-600">
              <MessageSquare className="w-4 h-4" />
              <span>AI Chart Assistant</span>
            </div>
          </div>

          {/* Messages */}
          <div className="flex-1 overflow-y-auto p-4 space-y-4">
            {messages.map((message) => (
              <div
                key={message.id}
                className={`flex ${message.type === 'user' ? 'justify-end' : 'justify-start'}`}
              >
                <div className={`flex gap-3 max-w-[85%] ${message.type === 'user' ? 'flex-row-reverse' : ''}`}>
                  <div className={`w-8 h-10 rounded-full flex items-center justify-center flex-shrink-0 ${
                    message.type === 'user' 
                      ? 'bg-blue-600' 
                      : 'bg-gray-100'
                  }`}>
                    {message.type === 'user' ? (
                      <img
                        src={userAvatarSrc}
                        className="w-4 h-4 rounded-full"
                        alt="User"
                        onError={(e) => {
                          e.target.src = '/proactive.png';
                        }}
                      />
                    ) : (
                      <img src={allySvg} className="w-4 h-4" alt="AI Assistant" />
                    )}
                  </div>
                  <div
                    className={`px-4 py-3 rounded-lg ${
                      message.type === 'user'
                        ? 'bg-blue-600 text-white'
                        : 'bg-gray-100 text-gray-800'
                    }`}
                  >
                    <p className="text-sm whitespace-pre-wrap">{message.content}</p>
                    <div className="text-xs opacity-70 mt-1">
                      {formatRelativeTime(message.timestamp)}
                    </div>
                  </div>
                </div>
              </div>
            ))}
            
            {(isLoading || isQuerying) && (
              <div className="flex justify-start">
                <div className="flex gap-3 max-w-[85%]">
                  <div className="w-[38px] h-[38px] rounded-full bg-gray-100 flex items-center justify-center flex-shrink-0">
                    <img src={allySvg} className="w-5 h-5" alt="AI Assistant" />
                  </div>
                  <div className="bg-gray-100 text-gray-800 px-4 py-3 rounded-lg">
                    <div className="flex items-center gap-2">
                      <Loader2 className="w-4 h-4 animate-spin" />
                      <span className="text-sm">Generating your chart...</span>
                    </div>
                  </div>
                </div>
              </div>
            )}
            
            <div ref={messagesEndRef} />
          </div>

          {/* Input */}
          <div className="p-4 border-t border-gray-100 bg-gray-50">
            <div className="flex gap-3">
              <input
                type="text"
                value={inputValue}
                onChange={(e) => setInputValue(e.target.value)}
                onKeyPress={handleKeyPress}
                placeholder="Describe how you'd like to modify your chart..."
                className="flex-1 px-4 py-3 border border-gray-300 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent"
                disabled={isLoading || isQuerying}
              />
              <button
                onClick={handleSendMessage}
                disabled={!inputValue.trim() || isLoading || isQuerying}
                className="px-4 py-3 bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors flex items-center gap-2"
              >
                {(isLoading || isQuerying) ? (
                  <Loader2 className="w-5 h-5 animate-spin" />
                ) : (
                  <>
                    <Send className="w-5 h-5" />
                    <span className="hidden sm:inline">Send</span>
                  </>
                )}
              </button>
            </div>
          </div>
        </div>

        {/* Right Side - Chart Display */}
        <div className="w-1/2 flex flex-col bg-white">
          <div className="p-4 border-b border-gray-100 bg-gray-50">
            <div className="flex items-center gap-2 text-sm text-gray-600">
              <BarChart3 className="w-4 h-4" />
              <span>{newChartData ? 'New Chart Preview' : 'Current Chart'}</span>
              {newChartData && (
                <div className="ml-auto flex items-center gap-1 text-green-600">
                  <Zap className="w-3 h-3" />
                  <span className="text-xs font-medium">Updated</span>
                </div>
              )}
            </div>
          </div>
          
          <div className="flex-1 p-6 overflow-hidden">
            <div className="h-full bg-white rounded-lg border border-gray-200 p-4">
              {newChartData ? (
                <ChartRenderer
                  chartData={{
                    type: newChartData.plot_type || 'bar',
                    data: newChartData.data,
                    x_axis: newChartData.x_axis,
                    y_axis: newChartData.y_axis,
                    title: newChartData.title
                  }}
                  onSaveChart={null}
                  isDashboard={true}
                  title={newChartData.title || 'New Chart'}
                />
              ) : (
                <ChartRenderer
                  chartData={{
                    type: currentChartData?.chart_type || currentChartData?.plot_type || currentChartData?.type || 'bar',
                    data: currentChartData?.chart_data?.data || currentChartData?.data || currentChartData?.chart_data || [],
                    x_axis: currentChartData?.chart_data?.x_axis_label || currentChartData?.chart_data?.x_axis || currentChartData?.x_axis_label || currentChartData?.x_axis,
                    y_axis: currentChartData?.chart_data?.y_axis_label || currentChartData?.chart_data?.y_axis || currentChartData?.y_axis_label || currentChartData?.y_axis,
                    title: currentChartData?.title || currentChartData?.prompt
                  }}
                  onSaveChart={null}
                  isDashboard={true}
                  title={currentChartData?.title || currentChartData?.prompt || 'Current Chart'}
                />
              )}
            </div>
          </div>
        </div>
      </div>

      {/* Notification */}
      {notification && (
        <div className={`fixed bottom-6 right-6 p-4 rounded-lg shadow-lg border ${
          notification.type === 'error' 
            ? 'bg-red-50 text-red-800 border-red-200' 
            : 'bg-green-50 text-green-800 border-green-200'
        }`}>
          <div className="flex items-center gap-2">
            {notification.type === 'error' ? (
              <X className="w-5 h-5" />
            ) : (
              <Check className="w-5 h-5" />
            )}
            {notification.message}
          </div>
        </div>
      )}
    </div>
  );
};

export default ChartEditInterface; 