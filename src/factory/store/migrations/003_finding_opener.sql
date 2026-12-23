-- core: role that opened a finding (an approval closes only its own role's findings)
ALTER TABLE findings ADD COLUMN opened_by TEXT;
