import React, { useState } from 'react';
import { useLanguage } from '../utils/i18n.jsx';
import { useAuth } from '../contexts/AuthContext';
import { ToastNotificationManager } from './ToastNotification';
import RotatingLoginHeading from './login/RotatingLoginHeading';
import loginBackground from '../assets/login/new_bg.svg';
import continueArrow from '../assets/login/continueArrow.png';

const LoginPage = () => {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState('');
  const { t } = useLanguage();
  const { login, clearError } = useAuth();
  const [showPassword, setShowPassword] = useState(false);
  const currentYear = new Date().getFullYear();

  const hostname = typeof window !== 'undefined' ? window.location.hostname : '';
  const subdomain = hostname.split('.')[0];
  let logoSrc = '/proactiveai_full.png';

  if (subdomain === 'tres') {
    logoSrc = '/tres.png';
  } else if (subdomain === 'maven') {
    logoSrc = '/maven.png';
  }

  const handleLoginSubmit = async (e) => {
    e.preventDefault();
    
    // Clear previous errors
    setError('');
    clearError();
    
    // Validate input
    if (!email.trim()) {
      setError('Please enter your email address');
      return;
    }
    
    if (!password.trim()) {
      setError('Please enter your password');
      return;
    }

    // Basic email validation
    const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
    if (!emailRegex.test(email.trim())) {
      setError('Please enter a valid email address');
      return;
    }

    try {
      setIsLoading(true);
      
      await login(email.trim(), password.trim());
    } catch (error) {
      console.error('Login error:', error);
      setError(error.message || 'Login failed. Please try again.');
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-[#000000] flex items-center justify-center px-4 py-8 relative overflow-hidden">
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0"
        style={{
          backgroundImage: `url(${loginBackground})`,
          backgroundSize: 'cover',
          backgroundPosition: 'center 80%',
          backgroundRepeat: 'no-repeat',
          // transform: 'scale(1.2)',
          transformOrigin: 'center center',
        }}
      />
      <ToastNotificationManager />

      <div className="relative z-10 w-full max-w-[650px] mt-45">
        <RotatingLoginHeading
          mainText="Proactive AI"
          ringText="WATCH THINK ACT"
          className="absolute left-1/2 -top-40 w-[820px] max-w-[95vw] -translate-x-1/2 origin-center scale-[0.82]"
        />

        <div className="w-full h-[322px] rounded-[32px] border-2 border-[#BBADFF]/50 bg-[linear-gradient(235.46deg,#7B5FFF_48.95%,#BBADFF_89.94%)]/30 overflow-hidden">
          <div
            className="w-full h-full rounded-[31px] p-[40px] flex flex-col gap-8 backdrop-blur-xl"
            style={{
              opacity: 1,
              background: '#7B61FF1A',
            }}
          >
          <div className="text-center mb-8">
            <h1
              className="text-white"
              style={{
                fontFamily: 'Inter Tight',
                fontWeight: 500,
                fontSize: '32px',
                lineHeight: '34px',
                letterSpacing: '0',
                verticalAlign: 'middle',
              }}
            >
              Sign in to Proactive AI
            </h1>
          </div>

          {error && (
            <div className="mb-4 rounded-md border border-red-400/40 bg-red-500/10 px-4 py-3 text-red-200 text-sm">
              {error}
            </div>
          )}

          <form onSubmit={handleLoginSubmit} className="space-y-5 max-w-3xl mx-auto -mt-2">
            <div className="flex flex-col sm:flex-row sm:items-center gap-3 sm:gap-10 w-full sm:w-[570px] sm:h-[40px]">
              <label
                htmlFor="email"
                className="text-white sm:w-[80px] sm:h-[15px] sm:shrink-0"
                style={{
                  fontFamily: 'Inter Tight',
                  fontWeight: 500,
                  fontSize: '13px',
                  lineHeight: '15px',
                  letterSpacing: '0',
                  verticalAlign: 'middle',
                }}
              >
                {t('emailLabel')}
              </label>
              <input
                type="email"
                id="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder={t('emailPlaceholder')}
                className="login-autofill-input w-full sm:w-[490px] h-[40px] rounded-[16px] border border-[#7B5FFF] text-white placeholder:text-white/75 placeholder:text-[14px] text-[14px] px-4 shadow-[0_0_12px_0_#19D3FF1A] focus:outline-none focus:border-[#3ddbfe] focus:ring-1 focus:ring-[#19D3FF] backdrop-blur-lg"
                style={{
                  fontFamily: 'Inter Tight',
                  background: 'linear-gradient(135deg, rgba(123, 95, 255, 0.1) 0%, rgba(187, 173, 255, 0.1) 100%)',
                }}
                disabled={isLoading}
                required
              />
            </div>

            <div className="flex flex-col sm:flex-row sm:items-center gap-3 sm:gap-10 w-full sm:w-[570px] sm:h-[40px]">
              <label
                htmlFor="password"
                className="text-white sm:w-[80px] sm:h-[15px] sm:shrink-0"
                style={{
                  fontFamily: 'Inter Tight',
                  fontWeight: 500,
                  fontSize: '13px',
                  lineHeight: '15px',
                  letterSpacing: '0',
                  verticalAlign: 'middle',
                }}
              >
                {t('passwordLabel')}
              </label>
              <div className="relative w-full sm:w-[490px]">
                <input
                  type={showPassword ? 'text' : 'password'}
                  id="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder={t('passwordPlaceholder')}
                  className="login-autofill-input w-full h-[40px] rounded-[16px] border border-[#7B5FFF] text-white placeholder:text-white/60 placeholder:text-[14px] text-[14px] px-4 pr-11 shadow-[0_0_12px_0_#19D3FF1A] focus:outline-none focus:border-[#3ddbfe] focus:ring-1 focus:ring-[#19D3FF] backdrop-blur-lg"
                  style={{
                    fontFamily: 'Inter Tight',
                    background: 'linear-gradient(135deg, rgba(123, 95, 255, 0.1) 0%, rgba(187, 173, 255, 0.1) 100%)',
                  }}
                  disabled={isLoading}
                  required
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((prev) => !prev)}
                  className="absolute inset-y-0 right-0 pr-3 flex items-center text-white/60 hover:text-white"
                  aria-label={showPassword ? 'Hide password' : 'Show password'}
                >
                  {showPassword ? (
                    <svg xmlns="http://www.w3.org/2000/svg" className="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M3 3l18 18M10.477 10.485A3 3 0 0113.5 13.5m-2.121-5.379A3 3 0 0115 12m4.746-2.246A10.478 10.478 0 0012 4.5c-1.82 0-3.53.457-5.024 1.254M6.228 6.228A10.45 10.45 0 003 12c1.422 3.288 4.555 5.5 9 5.5 1.13 0 2.21-.162 3.228-.462" />
                    </svg>
                  ) : (
                    <svg xmlns="http://www.w3.org/2000/svg" className="h-5 w-5" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.5} d="M2.25 12c1.5-4 5-7.5 9.75-7.5S20.25 8 21.75 12c-1.5 4-5 7.5-9.75 7.5S3.75 16 2.25 12z" />
                      <circle cx="12" cy="12" r="3" />
                    </svg>
                  )}
                </button>
              </div>
            </div>

            <div className="pt-2 flex justify-center">
              <button
                type="submit"
                disabled={isLoading}
                className="w-[118px] h-[32px] px-[20px] py-[8px] rounded-[16px] bg-[#1f2027] text-white font-medium hover:opacity-90 transition disabled:opacity-50 disabled:cursor-not-allowed inline-flex items-center justify-center gap-2"
              >
                {isLoading ? (
                  'Signing in...'
                ) : (
                  <>
                    <span
                      style={{
                        width: '54px',
                        height: '15px',
                        opacity: 1,
                        fontFamily: 'Inter Tight',
                        fontWeight: 600,
                        fontSize: '13px',
                        lineHeight: '15px',
                        letterSpacing: '0',
                        textAlign: 'center',
                        verticalAlign: 'middle',
                        display: 'inline-block',
                      }}
                    >
                      Continue
                    </span>
                    <img src={continueArrow} alt="" className="w-4 h-4" aria-hidden="true" />
                  </>
                )}
              </button>
            </div>
          </form>
          </div>
        </div>

        <div className="mt-12 px-6 py-2 text-center">
          <p
            style={{
              width: '244px',
              height: '17px',
              opacity: 1,
              fontFamily: 'Inter Tight',
              fontWeight: 500,
              fontSize: '13px',
              lineHeight: '17px',
              letterSpacing: '0',
              verticalAlign: 'middle',
              color: '#68696C',
              margin: '0 auto',
            }}
          >
            © {currentYear} ProactiveAI — All Rights Reserved.
          </p>
        </div>
      </div>
    </div>
  );
};

export default LoginPage; 