---
hide:
   - navigation
   - footer
---

# Terms of Service

**Last updated:** December 25, 2026

## 1. About these Terms

These Terms of Service ("**Terms**") form a binding agreement between you, whether on your own behalf or on behalf of an entity ("**you**" or "**Customer**"), and **dstack GmbH**, a German limited liability company with offices at Franz-Joseph-Straße 11, 80801 Munich, Germany ("**dstack**," "**we**," "**us**"). dstack GmbH is the contracting party under these Terms.

By accessing or using the Service (defined below), you accept these Terms. If you do not accept them, do not use the Service.

## 2. What these Terms cover

These Terms govern your access to and use of:

- the dstack website at dstack.ai; and
- the hosted service offered as **dstack Sky**, including its Bring Your Own Cloud (BYOC) and GPU Marketplace modes

(together, the "**Service**").

These Terms **do not** cover:

- **dstack OSS** — the open-source dstack project is licensed under the Mozilla Public License 2.0. Your use of dstack OSS is governed solely by that license, which is included in the [project repository](https://github.com/dstackai/dstack).
- **dstack Factory** (formerly dstack Enterprise) — commercial deployments of dstack Factory are governed by a separate written agreement between you and dstack. These Terms do not apply to dstack Factory.

## 3. The Service

dstack Sky is an orchestration service for GPU compute workloads. It is offered in two modes.

**BYOC (Bring Your Own Cloud).** You configure dstack Sky to provision and manage compute and storage on cloud accounts you own or control (for example AWS, GCP, Azure, or other supported providers). In BYOC mode, **dstack does not bill you for compute, storage, or other cloud resources** — those are billed by the upstream cloud provider directly to your cloud account, under your agreement with that provider. You are solely responsible for all charges, resources, and data on your cloud accounts, including where dstack Sky provisions a resource in error or fails to terminate it. Your relationship with each underlying cloud provider is governed exclusively by your agreement with that provider.

**GPU Marketplace.** In the GPU Marketplace, dstack relies on third-party cloud providers integrated into the marketplace to supply compute and storage capacity, which dstack makes available to you through dstack Sky. Pricing is set dynamically per provider and is shown in the console at the time of provisioning. Charges are deducted from your prepaid credit balance (see Section 5).

## 4. Your account

To use dstack Sky, you must register an account. You agree to:

- provide accurate registration information and keep it current;
- keep your credentials confidential and be responsible for all activity under your account, including activity by third parties; and
- meet the age of majority in your jurisdiction and, if registering on behalf of an entity, have authority to bind that entity to these Terms.

We may suspend or terminate accounts that contain materially inaccurate information or that breach these Terms.

## 5. Pricing, credits, and payment (GPU Marketplace)

**Credits.** You pay for GPU Marketplace usage by adding funds to a prepaid balance on your dstack Sky account. We refer to this balance as "**credits**." Credits are deducted as you consume compute and storage resources at the then-current prices.

**How marketplace pricing works.** In the GPU Marketplace, dstack relies on third-party cloud providers integrated into the marketplace to supply compute and storage capacity, which dstack makes available to you through dstack Sky. **dstack — not the upstream cloud provider — bills you for marketplace usage**, by deducting amounts from your credit balance. The price for each compute or storage resource is set by dstack. Pricing for each resource is shown in the console before you provision it.

**Price changes.** dstack reserves the right to change marketplace prices at any time, without prior notice, including in response to: changes in an upstream provider's pricing or terms; changes in, or termination of, dstack's commercial arrangements with an upstream provider; changes in availability, supply, or demand for any resource; or any other reason at dstack's discretion. The applicable price is the price in effect at the time the resource is consumed.

**Payment.** We accept payment by major credit and debit cards through our third-party payment processor (currently Stripe). We may change accepted payment methods and payment processors at any time. By providing payment information, you authorize us and our payment processor to charge your selected method for credits you purchase. All amounts are in US dollars unless otherwise stated.

**Automatic top-up.** While automatic top-up is enabled on your dstack Sky account, you authorize us to charge your saved payment method the amount you set, plus any applicable taxes, whenever your credit balance falls below the threshold you set.

**Chargebacks.** If a bank, card issuer, or payment provider reverses a payment for your dstack Sky account, whenever made and including an automatic top-up, your obligation to pay for the credits purchased with that payment is reinstated. You are also liable for any dispute fees, unless you are not responsible for the reversal. We may deduct these amounts from your credit balance.

**Taxes.** Prices are exclusive of taxes. You are responsible for any sales, use, value-added, or similar taxes, other than taxes on dstack's net income, and we may add such taxes to invoices where required by law.

**No refunds.** All payments are final. Credits and any other amounts you pay to dstack are **non-refundable**, are not redeemable for cash, and have no monetary value outside the Service. You agree that we do not refund credits for any reason, including unused balances at account closure, termination of your account for breach of these Terms or applicable law, and marketplace price changes. The same applies to service interruptions and to any act, omission, outage, or other issue caused by or attributable to an upstream cloud provider. Unused credits are forfeited upon account closure or termination (see Section 8).

**BYOC.** dstack does not currently charge for use of dstack Sky in BYOC mode.

## 6. Customer content and intellectual property

**Your content remains yours.** You retain all rights, title, and interest in the code, configurations, model artifacts, datasets, logs, outputs, and other content that you upload to, generate through, or process using the Service ("**Customer Content**"). You grant dstack a worldwide, non-exclusive, royalty-free license to host, copy, transmit, display, and process Customer Content solely to provide and operate the Service and to comply with applicable law.

**Your responsibility for Customer Content.** You are solely responsible for Customer Content, including its lawfulness, accuracy, and the rights you have in it. You must maintain your own backups of Customer Content; we do not provide backups and are not liable for the loss of data you have not backed up. You represent and warrant that Customer Content does not infringe any third party's rights and that you have all necessary rights, consents, and authorizations to use it through the Service.

**Feedback.** If you provide us with suggestions, ideas, bug reports, or other feedback about the Service ("**Feedback**"), you grant dstack a perpetual, irrevocable, royalty-free, worldwide license to use, modify, and incorporate the Feedback into our products and services without compensation. Feedback **does not include** Customer Content, code you author, configurations you create, datasets you upload, or model artifacts; dstack does not claim any right to any of these.

**Our IP.** Except for dstack OSS (which is governed by its open-source license), the dstack Sky platform, the dstack website, the dstack name and logos, and all related software and documentation are owned by dstack or its licensors. We grant you a limited, non-exclusive, non-transferable, revocable right to use the Service in accordance with these Terms; no other rights are granted, whether by implication, estoppel, or otherwise.

## 7. Acceptable use

You may not, and may not permit or enable others to:

- use the Service in violation of any applicable law or regulation;
- infringe the intellectual property, privacy, publicity, or other rights of any third party;
- mine, generate, or otherwise produce cryptocurrency or perform any cryptocurrency-related proof-of-work workloads — **cryptocurrency mining is expressly prohibited**;
- generate, store, transmit, or facilitate child sexual abuse material (CSAM) or any content that sexualizes minors, content that promotes terrorism or violent extremism, or content depicting non-consenting individuals;
- interfere with or disrupt the Service or attempt to gain unauthorized access to the Service, to other customers' workloads, or to any underlying systems or cloud-provider resources;
- probe, scan, or test the vulnerability of the Service except as expressly authorized by us in writing;
- circumvent rate limits, security controls, quotas, or other technical limitations of the Service;
- abuse, exhaust, or unreasonably burden the resources of dstack or any upstream cloud provider, including by triggering provider throttling or bans that affect other customers;
- impersonate any person or entity or misrepresent your affiliation;
- resell or commercially exploit the Service except as expressly permitted by us in writing; or
- scrape, crawl, or systematically extract content from the Service other than through documented APIs and within their published limits.

**Enforcement.** If we reasonably believe you are violating this Section, we may, in our discretion and with or without notice, suspend or terminate your access to the Service, remove or quarantine Customer Content, throttle workloads, or take other reasonable steps.

## 8. Suspension and termination

**By you.** You may stop using the Service and close your account at any time through the console or by contacting hello@dstack.ai.

**By us.** We may suspend or terminate any account at any time, with or without notice, including if: (a) you breach, or we reasonably suspect you have breached, these Terms or applicable law; (b) we reasonably believe your use or payments pose a security, legal, financial, or operational risk to dstack, to other customers, or to any upstream provider; (c) your credit balance is insufficient to cover usage, or a payment for your account is disputed or reversed; (d) required by law; or (e) we discontinue the Service or any material part of it. Suspension or termination does not entitle you to a refund.

We may suspend your access to the Service while we investigate any suspected breach of these Terms, and we are not obligated to share the results of any such investigation.

**Effect of termination.** On termination of your account:

- your right to use the Service ends immediately;
- any active workloads may be stopped;
- Customer Content stored within dstack Sky may be deleted in accordance with our standard retention practices, typically within 30 days of account closure (longer where required by law or legal hold);
- unused credits are forfeited; and
- accrued payment obligations, together with Sections 5 (taxes, no refunds, and chargebacks), 6 (Customer content and intellectual property), 8 (this section), 9 (disclaimers), 10 (limitation of liability), 11 (indemnification), 12 (export control), 13 (privacy), 15 (governing law and dispute resolution), and 16 (miscellaneous), survive any termination or expiration of these Terms.

We will use commercially reasonable efforts to allow you to export Customer Content before deletion, except where termination is due to your material breach or to unlawful activity.

## 9. Disclaimers

THE SERVICE IS PROVIDED **"AS IS" AND "AS AVAILABLE."** TO THE MAXIMUM EXTENT PERMITTED BY LAW, DSTACK DISCLAIMS ALL WARRANTIES, EXPRESS OR IMPLIED, INCLUDING ANY WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE, NON-INFRINGEMENT, ACCURACY, AND ANY WARRANTIES ARISING FROM COURSE OF DEALING, USAGE, OR TRADE PRACTICE.

WITHOUT LIMITING THE ABOVE, DSTACK DOES NOT WARRANT THAT:

- THE SERVICE WILL BE UNINTERRUPTED, TIMELY, SECURE, OR ERROR-FREE;
- ANY DATA STORED OR PROCESSED THROUGH THE SERVICE WILL BE PRESERVED, AVAILABLE, OR RECOVERABLE;
- ANY PARTICULAR COMPUTE CAPACITY, GPU TYPE, REGION, OR PRICE WILL BE AVAILABLE FROM ANY UPSTREAM CLOUD PROVIDER; OR
- WORKLOADS WILL PRODUCE ANY PARTICULAR RESULT, INCLUDING WITH RESPECT TO MACHINE-LEARNING TRAINING OR INFERENCE OUTPUTS.

DSTACK DOES NOT OFFER A SERVICE-LEVEL AGREEMENT OR UPTIME COMMITMENT UNDER THESE TERMS. ANY SLA OR SERVICE COMMITMENT MUST BE SEPARATELY AGREED IN WRITING (FOR EXAMPLE, UNDER A SEPARATE WRITTEN AGREEMENT FOR DSTACK FACTORY).

**Not tailored to industry-specific regulations.** The Service is not designed or tailored to comply with industry-specific laws or regulations such as the Health Insurance Portability and Accountability Act (HIPAA), the Federal Information Security Management Act (FISMA), or the Gramm-Leach-Bliley Act (GLBA). You must not use the Service to process data subject to these or similar regulations unless we have separately agreed in writing to support your specific compliance requirements.

## 10. Limitation of liability

**Liability.** Our liability for damages is governed only by this Section, notwithstanding any other Section. We are liable without limit for damage caused intentionally or by gross negligence by us, our legal representatives, or persons we use to perform our obligations, for injury to life, limb, or health, and under the German Product Liability Act. As BYOC mode is provided free of charge, our liability in BYOC mode, including for charges on your cloud accounts, is limited to the cases set out in the preceding sentence. Otherwise, for slight negligence, we are liable only for breach of an obligation whose fulfilment makes the proper performance of these Terms possible in the first place and on whose observance you may regularly rely, and only up to the damage that is foreseeable and typical for this type of contract. Our liability without fault for defects that exist when the contract is concluded (Section 536a (1) of the German Civil Code) is excluded. Any other liability is excluded.

## 11. Indemnification

You will defend, indemnify, and hold harmless dstack and its affiliates, and their respective officers, directors, employees, and agents, from and against any third-party claim, demand, action, or proceeding, and any related losses, damages, liabilities, judgments, settlements, fines, costs, and reasonable attorneys' fees, arising out of or relating to:

- your Customer Content;
- your use of the Service;
- your breach of these Terms (including the Acceptable Use section); or
- your violation of any law or any rights of any third party.

This obligation does not apply where you are not responsible for the claim.

We may assume exclusive defense and control of any matter for which you are required to indemnify us, in which case you will cooperate at your expense.

## 12. Export control and compliance

You represent and warrant that your use of the Service complies with all applicable export-control, sanctions, and trade laws and regulations, including those administered by the U.S. Department of the Treasury's Office of Foreign Assets Control (OFAC) and the U.S. Department of Commerce's Bureau of Industry and Security (BIS), and any equivalent authorities in your jurisdiction. You may not use the Service, or provide any person with access to it, where United Nations, European Union, or German sanctions prohibit us from providing it.

## 13. Privacy

Our [Privacy Policy](https://dstack.ai/privacy/) describes how we process personal data.

## 14. Modifications

We may change these Terms from time to time. The "Last updated" date at the top of these Terms indicates when they were most recently changed. We reserve the right to update these Terms and, for material changes, will use commercially reasonable efforts to inform you in advance — for example, by email to the address on your account or by an in-product notice. Your continued use of the Service after a change takes effect constitutes acceptance of the updated Terms. If you do not agree to a change, you must stop using the Service.

Changes to dstack Sky pricing are governed by Section 5 (Pricing, credits, and payment) and are not subject to the advance-notice provision of this Section.

## 15. Governing law and dispute resolution

**Governing law.** These Terms are governed by the laws of Germany, without regard to its conflict-of-laws principles. The United Nations Convention on Contracts for the International Sale of Goods does not apply. If you are a consumer resident in the European Union, you also have the protection of the mandatory provisions of the law of your country of residence.

**Jurisdiction.** The courts of Munich, Germany, have exclusive jurisdiction over any dispute arising out of or relating to these Terms or the Service, unless you are a consumer resident in the European Union.

**Class-action waiver.** You may bring claims against us only in your individual capacity, and not as part of any class, consolidated, or representative action.

## 16. Miscellaneous

**Entire agreement.** These Terms (together with any documents referenced in them) constitute the entire agreement between you and dstack regarding the Service and supersede any prior agreements on the same subject.

**Assignment.** You may not assign these Terms without our prior written consent. We may assign these Terms in connection with a merger, acquisition, financing, sale of assets, or by operation of law.

**Severability.** If any provision of these Terms is held unenforceable, the remaining provisions will continue in full force, and the unenforceable provision will be modified to the minimum extent necessary to make it enforceable while preserving its intent.

**No waiver.** Our failure to enforce any provision is not a waiver of that or any other provision.

**No agency.** Nothing in these Terms creates an agency, partnership, joint venture, or employment relationship between you and dstack.

**Force majeure.** We are not liable for any failure or delay in performance caused by circumstances beyond our reasonable control.

**Electronic communications.** You consent to receive communications from us electronically. Agreements, notices, disclosures, and other communications that we provide electronically satisfy any legal requirement that they be in writing.

**Contact.** You can contact us about these Terms at **hello@dstack.ai** or at:

> dstack GmbH<br>
> Franz-Joseph-Straße 11<br>
> 80801 Munich<br>
> Germany
