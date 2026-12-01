import React, { useState, useEffect } from 'react';
import { Loader2, Database, BarChart3, CheckCircle, Clock } from 'lucide-react';

const DashboardGenerationModal = ({ 
  isOpen, 
  onClose, 
  onComplete, 
  connectionName = "your database",
  streamingMessage = '',
  streamingStep = 0
}) => {
  const [timeElapsed, setTimeElapsed] = useState(0);
  const [currentStep, setCurrentStep] = useState(0);

  const steps = [
    {
      id: 'analyzing',
      title: 'Analyzing Database Schema',
      description: 'Our AI is examining your database structure to identify key tables and columns...',
      icon: Database,
      duration: 20
    },
    {
      id: 'generating',
      title: 'Building Multiple Dashboards',
      description: 'Creating Sales, Product, and Customer dashboards with personalized widgets...',
      icon: BarChart3,
      duration: 30
    },
    {
      id: 'finalizing',
      title: 'Finalizing All Dashboards',
      description: 'Adding the finishing touches and organizing widgets across all dashboards...',
      icon: CheckCircle,
      duration: 10
    }
  ];

  useEffect(() => {
    if (!isOpen) {
      setTimeElapsed(0);
      setCurrentStep(0);
      return;
    }

    const timer = setInterval(() => {
      setTimeElapsed(prev => {
        const newTime = prev + 1;
        
        // Auto-progress through steps every 10 seconds
        if (newTime >= 10 && currentStep === 0) {
          setCurrentStep(1);
        } else if (newTime >= 20 && currentStep === 1) {
          setCurrentStep(2);
        }
        
        return newTime;
      });
    }, 1000);

    return () => clearInterval(timer);
  }, [isOpen, currentStep]);

  const getProgressPercentage = () => {
    if (streamingMessage.toLowerCase().includes('finished')) {
      return 100;
    }
    // Estimate progress based on current step and time within step
    const baseProgress = currentStep * 33;
    const timeInCurrentStep = timeElapsed - (currentStep * 10);
    const stepProgress = Math.min((timeInCurrentStep / 10) * 33, 33);
    return Math.min(baseProgress + stepProgress, 95);
  };

  const formatTime = (seconds) => {
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}:${secs.toString().padStart(2, '0')}`;
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50">
      <div className="bg-[#11131A] border border-white/10 rounded-lg p-8 max-w-md w-full mx-4 relative">
        {/* Header */}
        <div className="text-center mb-6">
          <div className="w-16 h-16 bg-blue-500/15 border border-blue-400/30 rounded-full flex items-center justify-center mx-auto mb-4">
            <BarChart3 className="w-8 h-8 text-blue-300" />
          </div>
          <h2 className="text-2xl font-bold text-white mb-2">
            Building Your Dashboards
          </h2>
          <p className="text-gray-300">
            {streamingMessage || `Connection successful! We're analyzing ${connectionName} and creating multiple pre-defined dashboards for you.`}
          </p>
        </div>

        {/* Progress Bar */}
        <div className="mb-6">
          <div className="flex justify-between items-center mb-2">
            <span className="text-sm font-medium text-gray-300">Progress</span>
            <span className="text-sm text-gray-400">{Math.round(getProgressPercentage())}%</span>
          </div>
          <div className="w-full bg-white/10 rounded-full h-2">
            <div 
              className="bg-blue-600 h-2 rounded-full transition-all duration-1000 ease-out"
              style={{ width: `${getProgressPercentage()}%` }}
            />
          </div>
        </div>

        {/* Steps */}
        <div className="space-y-4 mb-6">
          {steps.map((step, index) => {
            const StepIcon = step.icon;
            const isActive = index === currentStep;
            const isCompleted = index < currentStep;
            
            return (
              <div 
                key={step.id}
                className={`flex items-start space-x-3 p-3 rounded-lg transition-all duration-300 ${
                  isActive ? 'bg-blue-500/15 border border-blue-400/30' : 
                  isCompleted ? 'bg-emerald-500/15 border border-emerald-400/30' : 
                  'bg-[#1B1C21] border border-white/10'
                }`}
              >
                <div className={`flex-shrink-0 w-8 h-8 rounded-full flex items-center justify-center ${
                  isActive ? 'bg-blue-600 text-white' :
                  isCompleted ? 'bg-emerald-600 text-white' :
                  'bg-white/10 text-gray-300'
                }`}>
                  {isCompleted ? (
                    <CheckCircle className="w-4 h-4" />
                  ) : isActive ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : (
                    <StepIcon className="w-4 h-4" />
                  )}
                </div>
                <div className="flex-1">
                  <h3 className={`font-medium ${
                    isActive ? 'text-blue-200' :
                    isCompleted ? 'text-emerald-200' :
                    'text-gray-200'
                  }`}>
                    {step.title}
                  </h3>
                  <p className={`text-sm ${
                    isActive ? 'text-blue-300' :
                    isCompleted ? 'text-emerald-300' :
                    'text-gray-400'
                  }`}>
                    {step.description}
                  </p>
                </div>
              </div>
            );
          })}
        </div>

        {/* Time and Info */}
        <div className="text-center">
          <div className="flex items-center justify-center space-x-2 text-sm text-gray-400 mb-3">
            <Clock className="w-4 h-4" />
            <span>Time elapsed: {formatTime(timeElapsed)}</span>
          </div>
          <p className="text-xs text-gray-500">
            {streamingMessage.toLowerCase().includes('finished') 
              ? 'Dashboard generation complete! Refreshing your dashboards...'
              : 'This process may take up to a minute while our AI analyzes your data structure and creates multiple dashboards with optimized widgets.'}
          </p>
        </div>
      </div>
    </div>
  );
};

export default DashboardGenerationModal;
