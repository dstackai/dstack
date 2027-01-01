// Example figures behind the stories. All of them are illustrative.

// Inputs include the cached prefix. Rates are illustrative USD per million tokens.
export const example = {
  input: 12_000,
  cached: 4_000,
  output: 2_000,
  rates: { input: 3, cached: 1.5, output: 15 },
  quota: 70_000,
  used: 28_000,
  credit: 0.9,
  operatorCredit: 12,
  gpuHours: 4,
  hourlyRate: 2,
};

export function usage(config: typeof example) {
  const { input, cached, output, rates, used, quota, credit, operatorCredit, gpuHours, hourlyRate } = config;
  const bill = ((input - cached) * rates.input + cached * rates.cached + output * rates.output) / 1e6;
  const money = (n: number) => '$' + n.toFixed(2);
  const k = (n: number) => n / 1000 + 'k';
  return {
    input: k(input) + ' input',
    cached: k(cached) + ' cached',
    output: k(output) + ' output',
    quotaBefore: k(used) + ' / ' + k(quota),
    quotaAfter: k(used + input + output) + ' / ' + k(quota),
    call: k(input + output),
    creditBefore: money(credit) + ' credit',
    creditAfter: money(credit - bill) + ' credit',
    charge: money(bill),
    tenantStart: money(operatorCredit) + ' left',
    afterCall: money(operatorCredit - bill) + ' left',
    gpuHours: gpuHours + ' GPU-h',
    computeCharge: money(gpuHours * hourlyRate),
    afterCompute: money(operatorCredit - bill - gpuHours * hourlyRate) + ' left',
  };
}

// A tuning sweep on one deployment. Throughput and TTFT are illustrative.
export const trials = [
  { batch: 8, tps: 920, ms: 190 },
  { batch: 16, tps: 1460, ms: 310 },
  { batch: 32, tps: 1820, ms: 670 },
];
export const budget = 500;
export const winner = trials.filter((v) => v.ms <= budget).sort((a, b) => b.tps - a.tps)[0];

// H100, USD per GPU-hour. In proportion to the towers of the Sky scene: 8, 6 and 4 plates.
export const offers = [
  { name: 'Cloud A', kind: 'on-demand', price: 4 },
  { name: 'Cloud B', kind: 'on-demand', price: 3 },
  { name: 'Cloud C', kind: 'spot', price: 2 },
];
// What runs on rented GPUs in the Sky story: a service, and a job whose spot node is taken back.
export const rentals = [
  { run: 'chat-api', offer: 1, gpus: 4, hours: 10 },
  { run: 'batch', offer: 2, gpus: 4, hours: 2 },
  { run: 'batch', offer: 1, gpus: 4, hours: 3 },
];
export const rentalCost = () => rentals.map((r) => r.gpus * r.hours * offers[r.offer].price);

// The training run in the picture: steps at which it saves, fails and where the story ends.
export const run = { checkpoint: 1000, fault: 1240, end: 1900 };

// Load on the decode group. dstack scales on requests per second, with a target for one replica.
export const traffic = { target: 3, before: 5, after: 8 };

// One request of a coding agent, from the GLM-5.3 benchmark on GB200 NVL72.
export const request = { input: 135, cached: 96, output: 1000 };

// What two outside customers used. One tile in the picture is half a million tokens. Prices are
// USD per million tokens and per GPU-hour.
export const customer = {
  input: 4,
  cached: 5,
  output: 1,
  prices: { input: 0.15, cached: 0.03, output: 0.45 },
};
export const compute = { gpus: 16, hours: 6, price: 2.5 };
export function invoices() {
  const { input, cached, output, prices } = customer;
  const parts = [input * prices.input, cached * prices.cached, output * prices.output];
  return {
    tokens: parts,
    tokenTotal: parts.reduce((a, b) => a + b, 0),
    gpuHours: compute.gpus * compute.hours,
    computeTotal: compute.gpus * compute.hours * compute.price,
  };
}

// Tokens per megawatt with default settings and after tuning.
export const tuned = 1.9;
