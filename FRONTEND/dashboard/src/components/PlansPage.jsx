import React, { useMemo, useState } from 'react';
import { Check, Shield, RefreshCw, Lock, MessageCircle, Zap } from 'lucide-react';
import { useGetSubscriptionsQuery } from '../store/api/subscriptionApi';

const PlansPage = () => {
  const { data, isLoading, isError, error, refetch } = useGetSubscriptionsQuery();
  const [billingCycle, setBillingCycle] = useState('monthly');

  const plans = useMemo(() => {
    if (Array.isArray(data?.data)) return data.data;
    if (Array.isArray(data)) return data;
    return [];
  }, [data]);

  const getDisplayPrice = (plan) => {
    const monthlyRaw = plan?.monthly_price ?? plan?.price_monthly ?? plan?.price;
    const monthly = Number(monthlyRaw);
    if (!Number.isFinite(monthly)) return null;
    if (billingCycle === 'annually') {
      return Math.round(monthly * 0.8);
    }
    return monthly;
  };

  const getUsersFromFeatures = (plan) => {
    const features = Array.isArray(plan?.features) ? plan.features : [];
    const memberFeature = features.find((f) => /member/i.test(String(f)));
    if (!memberFeature) return null;
    const text = String(memberFeature);
    const unlimited = /unlimited/i.test(text);
    if (unlimited) return 'Unlimited users';
    const countMatch = text.match(/\d+/);
    if (countMatch) return `${countMatch[0]} users`;
    return text;
  };

  const getButtonLabel = (index, total) => {
    if (index === total - 1) return 'Contact sales';
    if (index === 1) return 'Upgrade Now';
    return 'Start Free Trial';
  };

  const bottomFeatures = [
    { icon: <Zap className="w-5 h-5 text-purple-400" />, title: '14 day free trial', desc: 'Explore all features with no credit card required.' },
    { icon: <RefreshCw className="w-5 h-5 text-purple-400" />, title: 'Cancel anytime', desc: 'No contracts. No commitments.' },
    { icon: <Lock className="w-5 h-5 text-purple-400" />, title: 'Enterprise-grade security', desc: 'SOC 2 compliant and your data is always protected.' },
    { icon: <MessageCircle className="w-5 h-5 text-purple-400" />, title: 'World-class support', desc: 'Get help from our team whenever you need it.' },
  ];

  return (
    <div className="min-h-full bg-[#0a0a12] text-white">
      <div className="max-w-[990px] mx-auto px-6 py-12 space-y-10">

        {/* Trust badge */}
        <div className="flex justify-center">
          <div className="inline-flex items-center gap-2 px-4 py-1.5 rounded-full border border-[#2e2e45] bg-[#14142a] text-sm text-gray-300">
            <Shield className="w-4 h-4 text-purple-400" />
            Trusted by 2,000+ teams worldwide
          </div>
        </div>

        {/* Heading */}
        <div className="text-center space-y-3">
          <h1 className="text-4xl md:text-5xl font-bold text-white leading-tight">
            Simple, transparent pricing<br />that grows with you
          </h1>
          <p className="text-gray-400 text-sm max-w-md mx-auto">
            Choose the plan that's right for your team. Upgrade, downgrade, or cancel anytime – no hidden fees.
          </p>
        </div>

        {/* Billing Toggle */}
        <div className="flex flex-col items-center gap-3">
          <div
            className="flex items-center bg-[#1C1D21] border border-[#2D2D2D] rounded-xl"
            style={{ width: 288, height: 58, gap: 12, paddingTop: 16, paddingRight: 16, paddingBottom: 16, paddingLeft: 20 }}
          >
            <span
              className={`transition-colors select-none ${billingCycle === 'monthly' ? 'text-white' : 'text-gray-500'}`}
              style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 13, lineHeight: '15px' }}
            >
              Monthly
            </span>
            <button
              onClick={() => setBillingCycle(billingCycle === 'monthly' ? 'annually' : 'monthly')}
              className={`relative inline-flex items-center flex-shrink-0 transition-colors duration-200 focus:outline-none ${
                billingCycle === 'annually' ? 'bg-[#fff]' : 'bg-[#374151]'
              }`}
              style={{ width: 44, height: 24, borderRadius: 32 }}
            >
              <span
                className={`inline-block bg-white shadow transform transition-transform duration-200 rounded-full`}
                style={{ width: 20, height: 20, transform: billingCycle === 'annually' ? 'translateX(22px)' : 'translateX(4px)' }}
              />
            </button>
            <span
              className={`transition-colors select-none ${billingCycle === 'annually' ? 'text-white' : 'text-gray-500'}`}
              style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 13, lineHeight: '15px' }}
            >
              Annual
            </span>
            <span
              className="text-white font-semibold flex-shrink-0"
              style={{ background: '#6200EE', borderRadius: 8, paddingTop: 4, paddingBottom: 4, paddingLeft: 8, paddingRight: 8, fontSize: 12 }}
            >
              Save 20%
            </span>
          </div>
          {billingCycle === 'annually' && (
            <p
              className="text-center"
              style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 13, lineHeight: '15px', letterSpacing: 0, color: '#9654F4' }}
            >
              Save 20% with annual billing ↑
            </p>
          )}
        </div>

        {/* Loading */}
        {isLoading && (
          <div className="text-center text-sm text-gray-400 py-8">Loading plans...</div>
        )}

        {/* Error */}
        {isError && (
          <div className="bg-red-900/20 border border-red-500/30 rounded-xl p-4 text-center max-w-sm mx-auto">
            <p className="text-sm text-red-400">
              Failed to load plans{error?.status ? ` (status ${error.status})` : ''}.
            </p>
            <button
              onClick={refetch}
              className="mt-2 text-sm text-purple-400 underline underline-offset-2 hover:text-white transition-colors"
            >
              Retry
            </button>
          </div>
        )}

        {/* Plans grid */}
        {!isLoading && !isError && (
          <>
            {plans.length === 0 ? (
              <div className="text-center text-sm text-gray-500 py-10 border border-[#2a2a3a] rounded-xl">
                No plans found.
              </div>
            ) : (
              <div className="flex flex-wrap justify-center gap-5 items-start pt-4">
                {plans.map((plan, index) => {
                  const isPopular = index === 1;
                  const price = getDisplayPrice(plan);
                  const isCustom = price === null;
                  const features = Array.isArray(plan?.features) ? plan.features : [];

                  return (
                    <div
                      key={plan?.key || plan?.id || plan?.name}
                      className={`relative flex flex-col transform-gpu transition-all duration-200 ease-out hover:scale-[1.02] hover:-translate-y-1 ${
                        isPopular
                          ? 'bg-[#1a0d2e] border-2 border-[#8E51FF] shadow-[0_0_60px_rgba(142,81,255,0.28)]'
                          : 'bg-[#13131e] border border-[#2D2D2D] hover:border-[#8E51FF]/50 hover:shadow-[0_8px_30px_rgba(142,81,255,0.15)]'
                      }`}
                      style={{ width: 300, gap: 15, borderRadius: 20, padding: 24 }}
                    >
                      {/* Most Popular badge */}
                      {isPopular && (
                        <div className="absolute top-1 left-1/2 -translate-x-1/2 whitespace-nowrap">
                          <span
                            style={{
                              display: 'inline-flex',
                              alignItems: 'center',
                              justifyContent: 'center',
                              width: 100,
                              height: 21,
                              paddingTop: 4,
                              paddingBottom: 4,
                              paddingLeft: 8,
                              paddingRight: 8,
                              borderRadius: 8,
                              background: '#6200EE',
                              fontFamily: "'Inter Tight', Inter, sans-serif",
                              fontWeight: 600,
                              fontSize: 11,
                              lineHeight: '13px',
                              letterSpacing: 0,
                              color: '#fff',
                              textTransform: 'uppercase',
                            }}
                          >
                            Most Popular
                          </span>
                        </div>
                      )}

                      {/* Plan icon + name */}
                      <div>
                        <div
                          className="flex items-center justify-center mb-3"
                          style={{ width: 44, height: 44, borderRadius: 8, background: '#5B21B666', padding: '2px 1px', gap: 10 }}
                        >
                          <Shield style={{ width: 16, height: 16, color: '#C4B5FD' }} />
                        </div>
                        <p style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 600, fontSize: 24, lineHeight: '27px', letterSpacing: 0, color: '#E9E9E9', marginBottom: 8 }}>
                          {plan?.label || plan?.name || 'Unnamed Plan'}
                        </p>
                        <p style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 13, lineHeight: '19px', letterSpacing: 0, color: '#98989A', marginTop: 4 }}>
                          {plan?.description || 'For teams of all sizes.'}
                        </p>
                      </div>

                      {/* Price */}
                      <div>
                        {isCustom ? (
                          <p className="text-5xl font-bold text-white">Custom</p>
                        ) : (
                          <div className="flex items-end gap-1">
                            <span style={{ fontFamily: "'IBM Plex Mono', monospace", fontWeight: 600, fontSize: 52, lineHeight: '55px', color: '#E9E9E9' }}>${price}</span>
                            <span style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 13, lineHeight: '24px', color: '#98989A', marginBottom: 6 }}>/month</span>
                          </div>
                        )}
                        <p style={{ fontWeight: 500, fontSize: 13, lineHeight: '19px', letterSpacing: 0, color: '#98989A', marginTop: 4 }}>
                          {isCustom ? 'Custom pricing' : `Billed ${billingCycle === 'annually' ? 'annually' : 'monthly'}`}
                        </p>
                      </div>

                      {/* CTA Button */}
                      <button
                        className="w-full font-semibold transform-gpu transition-all duration-200 ease-out hover:scale-[1.03] active:scale-95"
                        style={{
                          height: 40,
                          borderRadius: 8,
                          color: '#fff',
                          paddingTop: 8,
                          paddingBottom: 8,
                          paddingLeft: 12,
                          paddingRight: 12,
                          fontSize: 13,
                          fontWeight: 600,
                          border: '1px solid transparent',
                          background: isPopular
                            ? 'linear-gradient(88.95deg, #8133F1 0%, #6200EE 100%)'
                            : 'linear-gradient(rgb(19, 19, 30), rgb(19, 19, 30)) padding-box, linear-gradient(265.69deg, rgb(0, 229, 255), rgb(123, 95, 255)) border-box',
                          boxShadow: isPopular ? '0px 4px 8px 0px #0000001A' : undefined,
                        }}
                      >
                        {getButtonLabel(index, plans.length)}
                      </button>

                      {/* Divider */}
                      

                      {/* Features */}
                      <ul className="space-y-2.5 flex-1 mt-4">
                        {features.length > 0 ? (
                          features.map((feature) => (
                            <li key={feature} className="flex items-start gap-2.5">
                              <Check style={{ width: 16, height: 16, color: '#9654F4', flexShrink: 0, marginTop: 1 }} />
                              <span style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 15, lineHeight: '17px', letterSpacing: 0, color: '#FFFFFF' }}>{feature}</span>
                            </li>
                          ))
                        ) : (
                          getUsersFromFeatures(plan) && (
                            <li className="flex items-start gap-2.5">
                              <Check style={{ width: 16, height: 16, color: '#9654F4', flexShrink: 0, marginTop: 1 }} />
                              <span style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 15, lineHeight: '17px', letterSpacing: 0, color: '#FFFFFF' }}>{getUsersFromFeatures(plan)}</span>
                            </li>
                          )
                        )}
                      </ul>

                      {/* See all features */}
                      <button
                        className="text-left mt-1 transition-colors duration-150"
                        style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 13, lineHeight: '15px', letterSpacing: 0, color: '#9654F4' }}
                        onMouseEnter={e => e.currentTarget.style.color = '#fff'}
                        onMouseLeave={e => e.currentTarget.style.color = '#9654F4'}
                      >
                        see all features →
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </>
        )}

        {/* Bottom features bar */}
        <div className="rounded-2xl border border-[#252535] bg-[#13131e] px-6 py-5">
          <div className="grid grid-cols-2 md:grid-cols-4 gap-6">
            {bottomFeatures.map((item) => (
              <div key={item.title} className="flex flex-col gap-2">
                <div className="w-4 h-4 flex items-center justify-center [&>svg]:w-4 [&>svg]:h-4">
                  {item.icon}
                </div>
                <p style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 15, lineHeight: '17px', letterSpacing: 0, color: '#fff' }}>{item.title}</p>
                <p style={{ fontFamily: "'Inter Tight', Inter, sans-serif", fontWeight: 500, fontSize: 13, lineHeight: '15px', letterSpacing: 0, color: '#98989A' }}>{item.desc}</p>
              </div>
            ))}
          </div>
        </div>

      </div>
    </div>
  );
};

export default PlansPage;
