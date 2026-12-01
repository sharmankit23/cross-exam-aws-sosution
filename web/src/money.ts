// Rupees as Indians write them (12,33,582.00), straight from the API's string, never via a float:
// the last three digits of the whole part, then groups of two.

export function rupees(amount: string): string {
  const negative = amount.startsWith("-");
  const [whole, paise = "00"] = amount.replace("-", "").split(".");
  const last3 = whole.slice(-3);
  const rest = whole.slice(0, -3);
  const grouped = rest ? rest.replace(/\B(?=(\d{2})+(?!\d))/g, ",") + "," + last3 : last3;
  return `${negative ? "−" : ""}₹${grouped}.${paise.padEnd(2, "0").slice(0, 2)}`;
}

export function isZero(amount: string): boolean {
  return /^-?0*(\.0*)?$/.test(amount);
}
