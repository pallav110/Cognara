import React, { useState, useEffect } from 'react';
import {
  Info, MessageSquareText, Shield, Lock, RotateCcw, Lightbulb, Sparkles,
} from 'lucide-react';
import { API_BASE_URL } from '../config/api';
import { getAuthHeader } from '../utils/tokenManager';

const PersonaPage = () => {
  const [savingPersona, setSavingPersona] = useState(false);
  const [personaLoadingError, setPersonaLoadingError] = useState('');
  const [loadingPersonaProfile, setLoadingPersonaProfile] = useState(false);
  const [personaGeneralPrompt, setPersonaGeneralPrompt] = useState('');
  const [personaPrompt, setPersonaPrompt] = useState('');
  const [personaUserPrompt, setPersonaUserPrompt] = useState('');
  const [systemInstructionsEnabled, setSystemInstructionsEnabled] = useState(false);
  const [fillingGeneral, setFillingGeneral] = useState(false);
  const [fillingTechnical, setFillingTechnical] = useState(false);
  const [fillingPersona, setFillingPersona] = useState(false);

  useEffect(() => {
    const fetchPersona = async () => {
      try {
        setLoadingPersonaProfile(true);
        setPersonaLoadingError('');
        const response = await fetch(`${API_BASE_URL}/admin/organization-profile`, {
          method: 'GET',
          credentials: 'include',
          headers: { ...getAuthHeader() },
        });
        if (!response.ok) throw new Error(`Failed to load organization profile: ${response.status}`);
        const profile = await response.json();
        setPersonaGeneralPrompt(profile?.general_prompt || '');
        setPersonaPrompt(profile?.technical_prompt || '');
      } catch (error) {
        setPersonaLoadingError(error?.message || 'Failed to load persona settings.');
      } finally {
        setLoadingPersonaProfile(false);
      }
    };
    fetchPersona();
  }, []);

  const fillWithAI = async (type, setter, setLoading) => {
    setLoading(true);
    setPersonaLoadingError('');
    try {
      const response = await fetch(`${API_BASE_URL}/admin/organization-profile/suggest-prompt`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', ...getAuthHeader() },
        body: JSON.stringify({ type }),
      });
      if (!response.ok) throw new Error('Could not generate suggestion. Please try again.');
      const data = await response.json();
      setter(data.suggestion);
    } catch (error) {
      setPersonaLoadingError(error.message || 'Could not generate suggestion. Please try again.');
    } finally {
      setLoading(false);
    }
  };

  const handleSave = async () => {
    setSavingPersona(true);
    setPersonaLoadingError('');
    try {
      const body = new FormData();
      if (personaGeneralPrompt.trim()) body.append('general_prompt', personaGeneralPrompt.trim());
      if (personaPrompt.trim()) body.append('technical_prompt', personaPrompt.trim());
      const response = await fetch(`${API_BASE_URL}/admin/organization-profile`, {
        method: 'PUT',
        credentials: 'include',
        headers: { ...getAuthHeader() },
        body,
      });
      if (!response.ok) throw new Error(`Failed to save persona: ${response.status}`);
      const updated = await response.json();
      setPersonaGeneralPrompt(updated?.general_prompt || '');
      setPersonaPrompt(updated?.technical_prompt || '');
      if (personaUserPrompt.trim()) {
        await fetch(`${API_BASE_URL}/auth/settings`, {
          method: 'PUT',
          credentials: 'include',
          headers: { 'Content-Type': 'application/json', ...getAuthHeader() },
          body: JSON.stringify({ persona: { prompt: personaUserPrompt } }),
        });
      }
      if (typeof window !== 'undefined') {
        window.dispatchEvent(new CustomEvent('alertNotification', {
          detail: { type: 'GENERIC_SUCCESS', data: { message: 'Persona configuration saved successfully!', timestamp: new Date().toISOString() } },
        }));
      }
    } catch (error) {
      setPersonaLoadingError(error.message || 'Failed to save persona configuration. Please try again.');
    } finally {
      setSavingPersona(false);
    }
  };

  return (
    <div className="p-6  mx-auto">
      {/* Header */}
      <div className="flex items-start justify-between mb-6">
        <div>
          <h1 className="text-[24px] text-[#E9E9E9] leading-6 font-semibold">Persona Configuration</h1>
          <p className="text-[13px] text-gray-600 mt-2">Define how your AI behaves, responds, and uses context.</p>
        </div>
        <button
          type="button"
          onClick={() => {
            setPersonaGeneralPrompt('');
            setPersonaPrompt('');
            setPersonaUserPrompt('');
          }}
          className="flex items-center gap-2 px-4 py-2 text-[15px] font-semibold text-white border border-[#8E51FF]/50 rounded-lg hover:bg-[#8E51FF]/10 transition-colors"
          style={{ background: 'linear-gradient(#15161A, #15161A) padding-box, linear-gradient(265.69deg, #00E5FF -4.26%, #7B5FFF 105.92%) border-box', border: '1px solid transparent' }}
        >
          <RotateCcw className="w-3.5 h-3.5" />
          Reset to Default
        </button>
      </div>

      {loadingPersonaProfile && (
        <div className="text-sm text-gray-500 mb-4">Loading persona profile...</div>
      )}

      <div className="space-y-5">
        {/* Section 1: Behavior Instructions */}
        <div data-tour="persona-general" className="bg-[#26272B] border border-[#383838] rounded-2xl p-5">
          <div className="flex items-center justify-between mb-4">
            <div className="flex items-center gap-3">
              <div className="w-11 h-11 rounded-lg bg-[#5B21B6]/40 flex items-center justify-center flex-shrink-0">
                <MessageSquareText className="w-5 h-5 text-[#B78AF7]" />
              </div>
              <div className="flex flex-col">
                <div className="flex items-center gap-2"> 
                  <span className="text-[18px] font-semibold text-white">1. General Instructions</span>
                  <button type="button" className="text-gray-400 hover:text-gray-300 transition-colors" title="Define tone, personality, and response style">
                    <Info className="w-4 h-4" />
                  </button>
                </div>
                <p className="text-[13px] !text-[#98989A]">Define tone, personality, and response style.</p>
              </div>
            </div>
            <button
              type="button"
              onClick={() => fillWithAI('general', setPersonaGeneralPrompt, setFillingGeneral)}
              disabled={fillingGeneral}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-[#B78AF7] border border-[#8E51FF]/30 rounded-lg hover:bg-[#8E51FF]/10 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
            >
              <Sparkles className="w-3.5 h-3.5" />
              {fillingGeneral ? 'Generating...' : 'Fill with AI'}
            </button>
          </div>
          <div className="relative">
            <textarea
              value={personaGeneralPrompt}
              onChange={(e) => setPersonaGeneralPrompt(e.target.value)}
              maxLength={2000}
              placeholder={`e.g; Respond in a friendly and professional tone.\nKeep answers concise and easy to understand.\nAvoid jargon unless necessary.`}
              rows={7}
              className="w-full bg-[#1C1D21] border border-[#383838] text-white rounded-xl px-4 py-3 text-sm placeholder:text-gray-600 focus:outline-none resize-none focus:ring-1 focus:ring-[#8E51FF]"
            />
            <span className="absolute bottom-3 right-4 text-xs text-gray-600 select-none pointer-events-none">
              {personaGeneralPrompt.length} / 2000
            </span>
          </div>
          <div className="flex items-center gap-2 mt-2 px-1">
            <Lightbulb className="w-3.5 h-3.5 !text-[#98989A] flex-shrink-0" />
            <span className="text-[13px] !text-[#98989A]">Describe how the AI should communicate and what kind of personality it should have.</span>
          </div>
        </div>

        {/* Section 2: System Instructions */}
        <div data-tour="persona-technical" className="bg-[#26272B] border border-[#383838] rounded-2xl p-5">
          <div className="flex items-center justify-between mb-4">
            <div className="flex items-center gap-3">
              <div className="w-11 h-11 rounded-lg bg-[#5B21B6]/40 flex items-center justify-center flex-shrink-0">
                <Shield className="w-5 h-5 text-[#B78AF7]" />
              </div>
              <div className="flex flex-col">
                <div className="flex items-center gap-2">
                  <span className="text-[17px] font-semibold text-white">2. Technical Instructions</span>
                  <button type="button" className="text-gray-500 hover:text-gray-300 transition-colors" title="Add strict rules, constraints, or formatting instructions">
                    <Info className="w-4 h-4" />
                  </button>
                </div>
                <p className="text-[13px] text-gray-400">Add strict rules, constraints, or formatting instructions.</p>
              </div>
            </div>
            <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => fillWithAI('technical', setPersonaPrompt, setFillingTechnical)}
              disabled={fillingTechnical || !systemInstructionsEnabled}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-[#B78AF7] border border-[#8E51FF]/30 rounded-lg hover:bg-[#8E51FF]/10 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
            >
              <Sparkles className="w-3.5 h-3.5" />
              {fillingTechnical ? 'Generating...' : 'Fill with AI'}
            </button>
            <label className="flex items-center gap-2 cursor-pointer select-none">
              <span className="text-[13px] text-gray-300">Enable Advanced Instructions</span>
              <div
                onClick={() => setSystemInstructionsEnabled((v) => !v)}
                className={`relative w-11 h-6 rounded-full transition-colors duration-200 ${systemInstructionsEnabled ? 'bg-[#8E51FF]' : 'bg-[#1C1D21]'}`}
              >
                <span className={`absolute top-0.5 left-0.5 w-5 h-5 bg-[#D9D9D9] rounded-full shadow transition-transform duration-200 ${systemInstructionsEnabled ? 'translate-x-5' : 'translate-x-0'}`} />
              </div>
            </label>
            </div>
          </div>
          <div className="relative">
            <textarea
              value={personaPrompt}
              onChange={systemInstructionsEnabled ? (e) => setPersonaPrompt(e.target.value) : undefined}
              readOnly={!systemInstructionsEnabled}
              maxLength={2000}
              placeholder={`e.g; Always follow the specified JSON format.\nDo not make assumptions.\nIf data is missing, ask for clarifications.`}
              rows={7}
              className={`w-full !bg-[#1C1D21] border border-[#383838] text-white rounded-xl px-4 py-3 text-sm placeholder:text-gray-600 focus:outline-none resize-none transition-opacity ${!systemInstructionsEnabled ? 'opacity-40 cursor-default' : 'focus:ring-1 focus:ring-[#8E51FF]'}`}
            />
            <span className="absolute bottom-3 right-4 text-xs text-gray-600 select-none pointer-events-none">
              {personaPrompt.length} / 2000
            </span>
          </div>
          <div className="flex items-center gap-2 mt-2 px-1">
            <Lock className="w-3.5 h-3.5 !text-[#98989A] flex-shrink-0" />
            <span className="text-[13px] !text-[#98989A]">Enable advanced instructions to provide detailed system-level rules and constraints.</span>
          </div>
        </div>

        {/* Section 3: User Persona */}
        <div data-tour="persona-user" className="bg-[#26272B] border border-[#383838] rounded-2xl p-5">
          <div className="flex items-center justify-between mb-4">
            <div className="flex items-center gap-3">
              <div className="w-11 h-11 rounded-lg bg-[#5B21B6]/40 flex items-center justify-center flex-shrink-0">
                <Sparkles className="w-5 h-5 text-[#B78AF7]" />
              </div>
              <div className="flex flex-col">
                <div className="flex items-center gap-2">
                  <span className="text-[17px] font-semibold text-white">3. User Persona</span>
                  <button type="button" className="text-gray-500 hover:text-gray-300 transition-colors" title="Describe your role and context">
                    <Info className="w-4 h-4" />
                  </button>
                </div>
                <p className="text-[13px] text-gray-400">Describe your role, goals, and how you prefer to work with the AI.</p>
              </div>
            </div>
            <button
              type="button"
              onClick={() => fillWithAI('persona', setPersonaUserPrompt, setFillingPersona)}
              disabled={fillingPersona}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-[#B78AF7] border border-[#8E51FF]/30 rounded-lg hover:bg-[#8E51FF]/10 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
            >
              <Sparkles className="w-3.5 h-3.5" />
              {fillingPersona ? 'Generating...' : 'Fill with AI'}
            </button>
          </div>
          <div className="relative">
            <textarea
              value={personaUserPrompt}
              onChange={(e) => setPersonaUserPrompt(e.target.value)}
              maxLength={2000}
              placeholder={`e.g; I am a data analyst focused on e-commerce metrics.\nI prefer concise answers with supporting data.\nAlways show SQL queries when relevant.`}
              rows={7}
              className="w-full bg-[#1C1D21] border border-[#383838] text-white rounded-xl px-4 py-3 text-sm placeholder:text-gray-600 focus:outline-none resize-none focus:ring-1 focus:ring-[#8E51FF]"
            />
            <span className="absolute bottom-3 right-4 text-xs text-gray-600 select-none pointer-events-none">
              {personaUserPrompt.length} / 2000
            </span>
          </div>
          <div className="flex items-center gap-2 mt-2 px-1">
            <Info className="w-3.5 h-3.5 text-gray-500 flex-shrink-0" />
            <span className="text-[12px] text-gray-500">Personalize how the AI understands your context and priorities.</span>
          </div>
        </div>

        {personaLoadingError && (
          <div className="bg-red-900/20 border border-red-700/40 rounded-xl p-3">
            <p className="text-sm text-red-300">{personaLoadingError}</p>
          </div>
        )}

        {/* Save */}
        <div className="flex items-center justify-end pt-2">
          <button
            data-tour="persona-save"
            type="button"
            onClick={handleSave}
            disabled={savingPersona || (!personaGeneralPrompt.trim() && !personaPrompt.trim() && !personaUserPrompt.trim())}
            className="flex items-center gap-2 global-button disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {savingPersona ? 'Saving...' : 'Save Configuration'}
          </button>
        </div>
      </div>

    </div>
  );
};

export default PersonaPage;
