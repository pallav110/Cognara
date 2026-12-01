import React from 'react';
import { CheckCircle2, Circle, ChevronRight } from 'lucide-react';
import { useOnboarding } from '../context/OnboardingContext';

const STEPS = [
  { key: 'connection',    label: 'Create Connection' },
  { key: 'upload-files',  label: 'Upload Context Files' },
  { key: 'setup-persona', label: 'Set Up Persona' },
  { key: 'training',      label: 'Start Training Chat' },
];

const stepIndex = {
  'connection':    0,
  'upload-files':  1,
  'setup-persona': 2,
  'training':      3,
};

const OnboardingBanner = ({ onSkip, onNext, nextLabel }) => {
  const { isOnboarding, step } = useOnboarding();
  if (!isOnboarding) return null;

  const currentIdx = stepIndex[step] ?? 1;

  return (
    <div className="mb-5 rounded-xl border border-[#8E51FF]/30 bg-[#1a1236]/60 px-5 py-4 flex flex-col gap-3">
      <div className="flex items-center justify-between gap-4">
        <div className="flex items-center gap-2 flex-wrap">
          {STEPS.map((s, i) => {
            const done = i < currentIdx;
            const active = i === currentIdx;
            return (
              <React.Fragment key={s.key}>
                <div className="flex items-center gap-1.5">
                  {done ? (
                    <CheckCircle2 className="w-4 h-4 text-[#8E51FF]" />
                  ) : (
                    <Circle className={`w-4 h-4 ${active ? 'text-white' : 'text-white/30'}`} />
                  )}
                  <span className={`text-sm ${done ? 'text-[#B78AF7]' : active ? 'text-white font-medium' : 'text-white/30'}`}>
                    {s.label}
                  </span>
                </div>
                {i < STEPS.length - 1 && (
                  <ChevronRight className="w-3.5 h-3.5 text-white/20 flex-shrink-0" />
                )}
              </React.Fragment>
            );
          })}
        </div>

        <div className="flex items-center gap-2 flex-shrink-0">
          {onSkip && (
            <button
              type="button"
              onClick={onSkip}
              className="text-xs text-white/40 hover:text-white/70 transition-colors px-2 py-1"
            >
              Skip
            </button>
          )}
          {onNext && (
            <button
              type="button"
              onClick={onNext}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-white bg-[#8E51FF] rounded-lg hover:bg-[#7c3aed] transition-colors"
            >
              {nextLabel || 'Next'}
              <ChevronRight className="w-3.5 h-3.5" />
            </button>
          )}
        </div>
      </div>
    </div>
  );
};

export default OnboardingBanner;
