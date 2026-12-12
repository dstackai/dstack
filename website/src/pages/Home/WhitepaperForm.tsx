import { FormEvent, useState } from 'react';
import Button from '@cloudscape-design/components/button';
import Link from '@cloudscape-design/components/link';
import { mainButtonStyle } from '../../cloudscape-theme';
import { PRIVACY_URL, TERMS_URL } from '../../routes';

// "Whitepaper" in the dstack Factory box of "Get started": the box turns into this form, the
// paper's cover next to the fields. Download sends the details to dstack Sky, which adds the reader to
// Mailchimp, starts the PDF and returns to the box; Cancel returns without it. Every field is
// required; the browser's own validation says which one is missing.

const STATIC_ASSETS = 'https://dstack.ai/static-assets/static-assets';
const WHITEPAPER_URL = `${STATIC_ASSETS}/docs/dstack-whitepaper.pdf`;
const COVER_URL = `${STATIC_ASSETS}/images/dstack-whitepaper-cover.jpg`;
const CONTACT_URL = 'https://sky.dstack.ai/api/mailchimp/add_whitepaper_contact';

type FieldId = 'name' | 'email' | 'company' | 'title';
const FIELDS: { id: FieldId; label: string; autoComplete: string; type?: string }[] = [
  { id: 'name', label: 'Full name', autoComplete: 'name' },
  { id: 'email', label: 'Business email', autoComplete: 'email', type: 'email' },
  { id: 'company', label: 'Company', autoComplete: 'organization' },
  { id: 'title', label: 'Job title', autoComplete: 'organization-title' },
];

// ISO 3166-1 alpha-2 codes, shown by their English names.
const COUNTRY_CODES =
  'AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ ' +
  'CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO ' +
  'FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE ' +
  'JM JO JP KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO ' +
  'MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW ' +
  'PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM ' +
  'TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW';

const regionNames = new Intl.DisplayNames(['en'], { type: 'region' });
const COUNTRIES = COUNTRY_CODES.split(' ')
  .map(code => ({ code, name: regionNames.of(code) ?? code }))
  .sort((a, b) => a.name.localeCompare(b.name));

export function WhitepaperForm({ onClose }: { onClose: () => void }) {
  const [values, setValues] = useState<Record<FieldId, string>>({ name: '', email: '', company: '', title: '' });
  const [country, setCountry] = useState('');

  // Only called once the browser's validation passes.
  function submit(event: FormEvent) {
    event.preventDefault();
    // Not awaited: the download never depends on Sky.
    fetch(CONTACT_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        email: values.email,
        name: values.name,
        company: values.company,
        job_title: values.title,
        country: regionNames.of(country),
      }),
      keepalive: true,
    }).catch(() => {});
    const link = document.createElement('a');
    link.href = WHITEPAPER_URL;
    link.download = 'dstack-whitepaper.pdf';
    link.target = '_blank';
    link.rel = 'noopener';
    link.click();
    onClose();
  }

  return (
    <form className="gs-box gs-box--split" onSubmit={submit}>
      <div className="wpf">
        <div className="wpf__cover">
          <img src={COVER_URL} alt="" />
        </div>
        <div className="wpf__main">
          <div className="wpf__title">
            <h3>The dstack whitepaper</h3>
            <p>Capacity, inference, training and billing. PDF, 14 pages.</p>
          </div>
          <div className="wpf__grid">
            {FIELDS.map(field => (
              <label className="wpf__field" key={field.id}>
                <span>{field.label}</span>
                <input
                  type={field.type ?? 'text'}
                  required
                  autoComplete={field.autoComplete}
                  autoFocus={field.id === 'name'}
                  value={values[field.id]}
                  onChange={event => setValues(v => ({ ...v, [field.id]: event.target.value }))}
                />
              </label>
            ))}
            <label className="wpf__field wpf__field--wide">
              <span>Country</span>
              <select required autoComplete="country" value={country} onChange={event => setCountry(event.target.value)}>
                <option value="" disabled>Choose</option>
                {COUNTRIES.map(c => <option key={c.code} value={c.code}>{c.name}</option>)}
              </select>
            </label>
          </div>
        </div>
      </div>
      <div className="gs-boxfoot">
        <span className="gs-foot__note">
          By downloading, you agree to the{' '}
          <Link href={TERMS_URL} target="_blank" external fontSize="inherit">Terms</Link> and{' '}
          <Link href={PRIVACY_URL} target="_blank" external fontSize="inherit">Privacy policy</Link>
        </span>
        <div className="gs-foot__actions">
          <Button variant="primary" style={mainButtonStyle}>Download</Button>
          <Button formAction="none" onClick={onClose} style={mainButtonStyle}>Cancel</Button>
        </div>
      </div>
    </form>
  );
}
