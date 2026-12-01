import React, { createContext, useContext, useState, useEffect, useRef } from 'react';

const AIThinkingContext = createContext();

export const useAIThinking = () => {
  const context = useContext(AIThinkingContext);
  if (!context) {
    throw new Error('useAIThinking must be used within an AIThinkingProvider');
  }
  return context;
};

export const AIThinkingProvider = ({ children }) => {
  // Default stages
  const DEFAULT_STAGES = [
    'Analyzing Query',
    'Fetching Data',
    'Processing Information',
    'Finalizing Response'
  ];

  // State
  const [isAIThinking, setIsAIThinking] = useState(false);
  const [aiThinkingMessage, setAIThinkingMessage] = useState('AI is thinking...');
  // currentStage will be the stage label (string)
  const [currentStage, setCurrentStage] = useState(DEFAULT_STAGES[0]);
  const [progressStages, setProgressStages] = useState(DEFAULT_STAGES);

  // refs for interval and current index to avoid stale closures
  const intervalRef = useRef(null);
  const indexRef = useRef(0);

  useEffect(() => {
    // Clear any existing interval whenever these dependencies change
    const clearExisting = () => {
      if (intervalRef.current) {
        clearInterval(intervalRef.current);
        intervalRef.current = null;
      }
    };

    clearExisting();

    if (isAIThinking && progressStages.length > 0) {
      // Start from the beginning
      indexRef.current = 0;
      setCurrentStage(progressStages[0]);

      // Advance every 500ms (adjustable)
      intervalRef.current = setInterval(() => {
        // If we haven't reached last stage, advance
        if (indexRef.current < progressStages.length - 1) {
          indexRef.current += 1;
          setCurrentStage(progressStages[indexRef.current]);
        } else {
          // reached last stage -> stop interval (stay at final stage)
          clearExisting();
        }
      }, 500);
    } else {
      // Not thinking -> reset index and stage to first stage
      indexRef.current = 0;
      if (progressStages.length > 0) {
        setCurrentStage(progressStages[0]);
      } else {
        setCurrentStage('');
      }
    }

    // Cleanup on unmount or dependency change
    return () => {
      clearExisting();
    };
    // we intentionally depend on isAIThinking and progressStages (by reference),
    // so whenever stages are updated or thinking toggles, effect restarts.
  }, [isAIThinking, progressStages]);

  /**
   * setAIThinking(thinking, message = 'AI is thinking...', customStages = null)
   *
   * - thinking: boolean to start/stop the auto-advance
   * - message: optional message shown to user
   * - customStages: optional array of strings to replace default stages
   */
  const setAIThinking = (thinking, message = 'AI is thinking...', customStages = null) => {
    setAIThinkingMessage(message);

    if (customStages && Array.isArray(customStages) && customStages.length > 0) {
      setProgressStages(customStages);
      // If starting, ensure currentStage resets to first of custom stages immediately
      if (thinking) {
        indexRef.current = 0;
        setCurrentStage(customStages[0]);
      }
    } else if (!thinking) {
      // If stopping and no custom stages provided, reset to defaults
      setProgressStages(DEFAULT_STAGES);
      indexRef.current = 0;
      setCurrentStage(DEFAULT_STAGES[0]);
    }

    setIsAIThinking(!!thinking);
  };

  // Additionally expose current index for consumers if needed
  const currentStageIndex = progressStages.indexOf(currentStage);

  return (
    <AIThinkingContext.Provider
      value={{
        isAIThinking,
        aiThinkingMessage,
        currentStage,        // label string, e.g. "Analyzing Query"
        currentStageIndex,   // numeric index or -1 if not found
        progressStages, 
        setAIThinking
      }}
    >
      {children}
    </AIThinkingContext.Provider>
  );
};
