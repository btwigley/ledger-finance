-- Ledger: Starter categorization rules

INSERT INTO categorization_rules (priority, match_field, match_op, match_value, business_unit, expense_category, is_deductible, description) VALUES
(10, 'merchant_name', 'regex', '(vercel|netlify|cloudflare|aws|amazon web services|gcp|google cloud|digitalocean|linode|hetzner|fly.io|render|hostinger)', 'BUSINESS', 'hosting', 1, 'Hosting & cloud'),
(10, 'merchant_name', 'regex', '(github|gitlab|bitbucket|sentry|datadog|new relic|posthog|mixpanel)', 'BUSINESS', 'devtools', 1, 'Dev tools / observability'),
(10, 'merchant_name', 'regex', '(anthropic|openai|cursor|replit|jetbrains|figma|linear|notion|1password|tailscale)', 'BUSINESS', 'saas_tools', 1, 'SaaS dev tools'),
(10, 'merchant_name', 'regex', '(openrouter|elevenlabs|replicate)', 'BUSINESS', 'ai_apis', 1, 'AI API providers'),
(15, 'merchant_name', 'regex', '(coinbase|kraken|binance|gemini)', 'PERSONAL', 'exchange_fees', 0, 'Crypto exchanges'),
(20, 'merchant_name', 'regex', '(namecheap|godaddy|name.com|porkbun|hover)', 'BUSINESS', 'domains', 1, 'Domain registrars'),
(25, 'merchant_name', 'regex', '(meta platform|facebook ads|tiktok ads|google ads|x corp|twitter)', 'MARKETING', 'advertising', 1, 'Paid social / advertising'),
(30, 'merchant_name', 'regex', '(adobe|canva|shutterstock|unsplash)', 'BUSINESS', 'design_tools', 1, 'Design tools & stock assets'),
(50, 'pfc_detailed', 'regex', 'TRANSFER_IN|TRANSFER_OUT', 'TRANSFER', 'transfer', 0, 'Internal transfers'),
(50, 'pfc_primary', 'equals', 'INCOME', 'INCOME', 'income', 0, 'Income'),
(900, 'pfc_detailed', 'equals', 'FOOD_AND_DRINK_GROCERIES', 'PERSONAL', 'groceries', 0, 'Groceries'),
(900, 'pfc_detailed', 'equals', 'FOOD_AND_DRINK_RESTAURANT', 'PERSONAL', 'meals', 0, 'Restaurants'),
(900, 'pfc_detailed', 'equals', 'RENT_AND_UTILITIES_GAS_AND_ELECTRICITY', 'PERSONAL', 'utilities', 0, 'Gas & electric'),
(900, 'pfc_detailed', 'equals', 'RENT_AND_UTILITIES_INTERNET_AND_CABLE', 'PERSONAL', 'internet', 0, 'Internet & cable'),
(900, 'pfc_detailed', 'equals', 'TRANSPORTATION_GAS', 'PERSONAL', 'gas', 0, 'Fuel'),
(900, 'pfc_detailed', 'equals', 'TRANSPORTATION_PARKING', 'PERSONAL', 'parking', 0, 'Parking'),
(900, 'pfc_primary', 'equals', 'ENTERTAINMENT', 'PERSONAL', 'entertainment', 0, 'Entertainment');
