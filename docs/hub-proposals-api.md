# Hub proposals API (`tbo_smart.api.hub_proposals`), v3.5

**Status:** built 2026-10-19. The TBO Support hub's proposal builder (tbocloud/helpdesk
`docs/proposals.md`) calls these. What proposals are and do: `proposals.md`; the documents after
them (quotation, project agreement): `client-documents.md`, through the same methods. This file is the
contract: the hub builds against exactly this, and every change updates it in the same pull
request.

## 1. Calling it

Exactly as `hub-leads-api.md` §1: the hub's integration user's API key, **`acting_user`** on every
call (an enabled System User with a sales role, not an integration user; 403 otherwise), the call
runs as that person, writes are POST, errors are Frappe's (`PermissionError` 403,
`ValidationError` 417, `DoesNotExistError` 404). Every method but `get_proposal_options` needs TBO
Smart Settings → Proposals (417 "Proposals are not switched on." otherwise). Reading a proposal
needs read on its lead; changing it needs write on its lead. The AI methods need the AI on (417
otherwise) and count against the day's limit (417 "Today's AI proposal runs are used up.").

## 2. Methods

| Method | Verb | Arguments | Returns |
| --- | --- | --- | --- |
| `get_proposal_options` | GET | `acting_user` | `{enabled: false}` while off, else `Options` |
| `list_proposals` | GET | `lead`, `acting_user` | `[Row]` |
| `get_client_profile` | GET | `lead`, `acting_user` | `{profile: Profile, web_read_on, from_web}`: what the lead says and the website summary kept on it |
| `read_client_website` | POST | `lead`, `url?` (blank: the lead's website), `refresh` (0/1), `acting_user` | `{profile}` (about, industry, size, locations, current_software, key_processes, website); kept on the lead; 30 an hour per IP |
| `get_requirements_from_lead` | GET | `lead`, `acting_user` | `{text}`: the notes and minutes, newest first (no AI) |
| `extract_requirements` | POST | `lead`, `text`, `acting_user` | `{template, scoping: Scoping}` for presales to confirm; nothing saved |
| `read_chat_answer` | POST | `lead`, `question`, `text`, `acting_user` | `{language ("English" / "Malayalam" / "Mixed"), english, profile: {only the Profile fields given}, template, scoping: {only the Scoping keys given}}`: an off-script start-chat answer, one small call; nothing saved |
| `create_proposal` | POST | `lead`, `template?`, `ai_draft` (0/1), `scoping?` (JSON `Scoping`), `requirements?`, `client_profile` (JSON `Profile`, required: industry and pain_points), `chat?` (JSON `[ChatLine]`), `taxes_and_charges?` (a tax template, "" for no tax; none: the default), `acting_user` | `{proposal: Proposal, warnings: [text]}` |
| `create_document` | POST | `document_type` (`Quotation` (not while the proposal is the quotation), `Work Order`, `BRD`, `SRS`, `Implementation Plan`), `source?` (the step's `source` in the chain: the latest accepted document before it) or `lead?` (when the step has no `source`: made from the lead, filled from its `prefill`), `acting_user` | `{proposal: Proposal, warnings: [text]}` (`client-documents.md` §2, §9) |
| `get_document_chain` | GET | `lead`, `acting_user` | `Chain` |
| `skip_steps` | POST | `lead`, `document_types` (JSON list of steps: the types, `Project`, `UAT`), `reason` (required, up to 500), `status?` (`Skipped`, the default, or `Not used`), `acting_user` | `Chain` (`client-documents.md` §9.1) |
| `mark_sent_outside` | POST | `lead`, `filename`, `content` (base64, required: the file that went; the lead files' types and 10 MB), `note?` (up to 500), `document_type?` (`Proposal`, the only one), `acting_user` | `Chain` (the step Sent outside; the file on the lead; the lead at Proposal Sent) |
| `mark_accepted` | POST | `lead`, `note` (required, up to 500: how the client accepted), `document_type?` (`Proposal`, the only one), `acting_user` | `Chain` (sent from here: the proposal Accepted, as the client's Accept does; sent outside: the step Accepted outside, the lead at Closed – Won) |
| `bring_back_step` | POST | `lead`, `document_type`, `acting_user` | `Chain` (the step wanted again; undoes Skipped, Not used or Sent outside, never Accepted outside) |
| `get_project_plan` | GET | `name` (an approved plan), `acting_user` | `{plan, lead, client, project_name, solution_type, start, end, hub_project, phases: [{phase, start, end, tasks: [{subject, start, end, milestone}]}]}` (417 while not approved or undated) |
| `get_accepted_proposal` | GET | `name` (an accepted, latest proposal of a Content / Digital Marketing lead), `acting_user` | `{proposal, lead, lead_name, client, customer (the ERPNext Customer made from the lead, else null), tbo_lead_type, tbo_department, project_name, solution_type, start, end, months: [{month 1-6, start, end}], roadmap (the accepted 6-Month Roadmap text), deliverables (the accepted Deliverables text), hub_project}` (417 while not accepted or not that kind of proposal). `start` is the proposal's `start_date`, else the day it was accepted; `end` is six months later less a day |
| `link_project` | POST | `lead`, `project`, `plan?` (the approved plan of an ERP / Software lead) or `proposal?` (the accepted strategy proposal of a Content / Digital Marketing lead), not both; neither: a project made straight from the lead (kept on its Project step, while the chain's Project step offers `create`); `url?`, `acting_user` | `Chain` (the project, once; another name is 417; a document that is not the one its lead type makes a project from, or not the lead's, is 417) |
| `get_uat_cases` | GET | `name` (an approved plan), `acting_user` | `{srs, cases: [{fr, module, title, steps, expected}]}` (each FR of the approved SRS) |
| `record_uat` | POST | `name` (the plan) or `lead` (its project made straight from the lead), `status`, `signed_by?`, `acting_user` | `Chain` (Signed sets who and when, and the warranty's start the day after) |
| `save_questions` | POST | `name` (a draft BRD), `questions` (JSON `[{section_type, question}]`), `acting_user` | `Proposal` (answered questions kept) |
| `share_questionnaire` | POST | `name`, `acting_user` | `{proposal, url}`: the client's `/questions/<token>` link |
| `send_questionnaire` | POST | `name`, `recipients?`, `message?`, `acting_user` | `{proposal, url}` (an email on the lead) |
| `apply_answers` | POST | `name`, `acting_user` | `{proposal, sections: [headings rebuilt], warnings}` (417 with no new answers) |
| `get_proposal` | GET | `name`, `acting_user` | `Proposal` |
| `save_proposal` | POST | `name`, `data` (JSON: any of `title`, `letter_head` (blank: the default), `pricing_mode`, `valid_till`, `requirements`, `client_profile`, `scoping`, `modules`, `sections`, `start_date` (an agreement's), `taxes_and_charges` (the price's tax template, "" for no tax); `theme` is ignored), `acting_user` | `Proposal` with `warnings: [text]` (why the quotation couldn't be priced again) |
| `delete_proposal` | POST | `name`, `acting_user` | `{deleted: name}`. A **draft** only (refused once it went out, or when a later document was made from it), deleted for good with its quotation when that is a draft no other version prices from (else the quotation stays, linked to the version that prices from it); a deleted latest revision makes the one before it the latest again (`proposals.delete_draft`) |
| `finalise_proposal` | POST | `name`, `ready` (1: Mark ready, 0: Reopen), `acting_user` | `Proposal` (`ready_on` set or cleared) |
| `regenerate_section` | POST | `name`, `index`, `force` (0/1), `acting_user` | `{proposal, warnings, confirm}`: `confirm` (a question) when the section was edited by hand and `force` wasn't given; nothing changed then |
| `regenerate_proposal` | POST | `name`, `force` (0/1), `acting_user` | `{proposal, warnings, kept: [headings kept because edited by hand]}` |
| `change_template` | POST | `name`, `template`, `scoping?` (the answers the new template brings: its modules and add-ons; blank: the proposal's), `acting_user` | `{proposal, warnings, kept}`: a draft proposal (not marked ready) moved to another enabled template, same number; refused for other document types |
| `chat_edit` | POST | `name`, `message`, `acting_user` | `{proposal, reply, changes: [text], warnings}`: one small structured call; the transcript kept |
| `price_from_modules` | POST | `name`, `acting_user` | `Proposal` (the quotation's lines from the modules and the customisation days) |
| `share_proposal` | POST | `name`, `acting_user` | `{proposal, url}`: a draft goes out as Send does but without an email (refused with the reasons while anything blocks it); a sent one just gives its link |
| `upload_proposal_image` | POST | `name`, `filename`, `content` (base64), `acting_user` | `{file, url}`: put `file` in a section's `image`, then `save_proposal` |
| `use_library_image` | POST | `name`, `image` (a TBO Proposal Image), `acting_user` | `{file, url, alt}` |
| `get_exchange_rate` | GET | `currency`, `acting_user` | `{currency, exchange_rate}`: today's, to show prices before a save; 417 when ERPNext has no rate |
| `get_pricing_form` | GET | `name`, `acting_user` | the quotation builder (`lead_quotation.get_quotation_form`) |
| `save_pricing` | POST | `name`, `values` (JSON, `lead_quotation.save_quotation`'s values), `acting_user` | `Proposal` |
| `request_approval` | POST | `name`, `reason`, `acting_user` | `Proposal` |
| `send_proposal` | POST | `name`, `recipients?`, `message?`, `attach_pdf` (0/1), `cc?` (comma-separated), `subject?` (blank: the type's own, e.g. "{company}: our proposal"; spaces and line breaks collapsed, cut at 140), `acting_user` | `Proposal` |
| `create_revision` | POST | `name`, `acting_user` | the new `Proposal` |
| `save_email_template` | POST | `subject?`, `message?` (placeholders kept as typed: `{client}`, `{contact}`, `{title}`, `{my_name}`; the hub fills them in), `acting_user` | `Options` (anyone with write on Lead; subject up to 140, message up to 2,000 characters; blank: the standard wording) |
| `save_template` | POST | `data` (JSON `Template`, `name` blank for a new one), `acting_user` | `Options` |
| `set_default_letter_head` | POST | `letter_head?`, `acting_user` | `Options` |
| `get_proposal_library` | GET | `acting_user` | `Library` |
| `save_library_record` | POST | `kind` (`module`, `item`, `image`), `data` (JSON; `name` blank for a new module or item; an image is created only by upload), `acting_user` | `Library` (editors only, 403) |
| `delete_library_record` | POST | `kind`, `name`, `acting_user` | `Library` (editors only) |
| `upload_library_image` | POST | `filename`, `content` (base64), `data` (JSON: title, alt_text, sections, solution_types, modules), `acting_user` | `Library` (editors only; PNG / JPEG / WebP up to 5 MB; a public file) |
| `draft_library_module` | POST | `module`, `acting_user` | `{draft}`: the AI's draft of the module's text for the editor to review (editors only; nothing saved) |

`hub_leads.get_lead` also returns `proposals: [Row]` (every type), `documents: Chain` (null while
Proposals is off) and timeline items of `kind: "proposal"`; each of its `quotations` carries
`tbo_proposal` (the client document it prices) and `url` (its desk form), for staff only.

### 2.1 Shapes

```
Options = {enabled: true, ai, can_edit_templates, email_subject (true: `send_proposal` takes a
  `subject`; the hub shows its Subject box only then), email_template: {subject, message} (TBO
  Smart Settings → Proposal email subject / message, the team's one template; "" when blank),
  templates: [Template], packages: [names], section_types: [the 23 master sections, "Image",
  "Custom"], default_headings: {type: heading}, ai_sections: [the AI's section types],
  themes: ["Ivory"], pricing_modes: ["Itemised", "Consolidated"], questions: [scoping keys],
  hosting: ["Frappe Cloud", "On-premise", "Client's cloud", "TBO hosting"],
  profile_required: ["industry", "pain_points"],
  timelines: [{title, days}], payment_terms: [titles], amc_plans: [titles],
  catalogue: [Module], currency (the sales company's, for the start page's module prices),
  currencies: [{name, symbol}] (enabled in ERPNext: what a proposal can be priced in),
  branch_rate (TBO Smart Settings' Branch rate; 0: not set), day_rate (its Day rate),
  tax_templates: [{name, rows: [{label, rate}]}] (the company's, their "On Net Total" rows; []
  for a person who may not read them), default_tax (what a new proposal's price starts with; "": none), images: [{name, title, alt_text, sections, solution_types, url}],
  letter_heads: [{name, is_default}], default_letter_head, proposal_letter_head,
  document_types: [DocumentType] (the switched-on ones, in the chain's order),
  proposal_is_quotation (true: no Quotation step, the proposal's price is final;
  `client-documents.md` §1.1)}

DocumentType = {name ("Proposal" / "Quotation" / "Work Order"), label ("Project Agreement" for
  the work order), accepted_label ("Accepted", "Signed"), follows (the type it is made from:
  "Proposal" for the work order while the proposal is the quotation), section_types,
  default_headings: {type: heading}, ai_sections, priced (its quotation is its price), signature
  (the client signs with a designation), dated (Send needs the start date), questionnaire (the BRD)}

Questionnaire = {questions: [{name, section_type, question, answer, answered_on, applied,
  asked_by}], url (null until shared), open, sent_on, answered_on, new_answers}

Chain = {steps: [Step], next: null | {action ("create_proposal" / "create" / "open" /
  "create_project" / "uat"), document_type, label ("Review and send" for a draft, "Open the …"
  while with the client, "Revise the …" once declined or expired, "Create …", "New proposal",
  "Create project"), source? (create: the accepted document, null: from the lead),
  source_type? (create_project: the plan's or proposal's type, or "Lead"), name? (open, uat)},
  blocked: null | text (the lead is lost: nothing moves), can_steer (may skip, bring back and
  work out of order), note: null | text (the UAT waits for a project)}

Step = {document_type (a type, or "Project" / "UAT" after the plan), label, name, title,
  document_status (the document's own), status (the document's, or "Skipped" / "Not used" /
  "Sent outside" / "Accepted outside"),
  status_label, done, view_count, quotation_status, url? (the project),
  skipped: null | {status, reason, by, by_name, on, file, file_name} (`file`: the lead's File that
  went, for Sent and Accepted outside, while it is still on the lead; Accepted outside is `done`), implicit? (true: shown Not used because a
  later step started, nothing recorded; never the Proposal), wanted (brought back), actions:
  ["open", "create", "send_outside", "mark_accepted", "skip", "bring_back"] (what the acting user
  may do; the Proposal offers `send_outside`, never `skip`, and `mark_accepted` once it is with the
  client or sent outside), source (to make it from), prefill (made
  from the lead: the document it is filled from), in_order (it is the next step),
  create_refused: null | text}

Template = {name, template_name, solution_type, description, enabled, page_guide,
  questions: [keys], default_modules: [names],
  sections: [{section_type, enabled, heading, guidance, body}], packages: [names]}

Module = {name, module_name, solution_types (one a line), description, features, effort_days,
  default_price, item, fit, scope, deliverables, assumptions, out_of_scope, workflow,
  image_tag, srs_requirements, srs_roles, srs_screens, srs_validations, srs_notifications}

Profile = {name, website, about, industry, size, locations, current_software, key_processes,
  pain_points}

Scoping = {modules: [names], customisation, customisations: [{item, days, detail, price}] (price: set by hand, null: its days at the day rate), mobile_app,
  web_app, integrations, data_migration, users and companies (each a number, 0: not said, or
  "Unlimited"), branches (additional branches, 0-1000), branch_rate (a price per branch; null: the
  Branch rate setting), hosting, amc, timeline_weeks, source_code,
  architecture ("Simple" / "Detailed"), timeline_template, payment_terms, amc_plan,
  currency (null: the company's; every price in the scoping and the modules is in it),
  exchange_rate (the company currency one unit is worth; set here, one sent is ignored)}

ChatLine = {role: "presales" | "assistant", text, at?}

Row = {name, document_type, source_document, title, status, revision_no, is_latest, proposal_family, quotation, sent_on,
  view_count, last_viewed_on, decided_on, modified}

Proposal = {name, document_type, document_label, accepted_label, source_document, can_price,
  signature, dated, start_date, questionnaire: null | Questionnaire, delivery: null | {hub_project,
  uat_status, uat_signed_on, uat_signed_by, warranty_starts_on} (a plan), title, lead, lead_name, client, lead_email, template, solution_type,
  page_guide, prepared_by (full name), status, ready_on (null: not marked ready), theme ("Ivory"),
  pricing_mode, scoping: Scoping,
  requirements, client_profile: Profile, chat: [ChatLine],
  modules: [{module, module_name, fit, features, description, effort_days, rate,
    rate_overridden, item}],
  letter_head, letter_head_preview: null | {name, header, footer}, valid_till,
  sections: [{section_type, enabled, edited, ai (written by the AI), rebuildable, heading,
    body, image, image_url, image_alt, image_caption, image_size}],
  quotation: null | {…lead_quotation serialize, needs_approval, taxes: [{label, amount}] (each tax
    line as the page shows it, e.g. "GST 18%"), desk_url (the internal ERPNext Quotation's desk
    form, for staff; the client never sees its number)}, pricing: {segment,
    price_list, discount_band}, public_url (null while Draft), preview_url,
  revision_no, is_latest, revisions, changes_asked: null | {name, reason, by, on} (a draft
  revision after the client asked for changes on the version before), tracking, accepted_by (null,
  or who marked it accepted for the client), can_write, can_mark_accepted (a Proposal with the
  client, the latest version, and the acting user may steer the lead: `mark_accepted`),
  send_blockers: [text], share_blockers: [text] (the same without the email account),
  ai: null (not an editor) | {runs, input_tokens, output_tokens, cost_usd, estimate_tokens,
    daily_limit}}

Library = {can_edit, modules: [Module + enabled, sort_order], items: [{name, library, title,
  body, group, condition, weeks, amount, solution_types, sort_order, enabled}],
  images: [{name, image, url, title, alt_text, sections, solution_types, modules, enabled}],
  libraries: [kinds], conditions: [conditions], fits, hosting, scope_groups,
  clause_groups (an Agreement Clause's `group`: Change Requests, Intellectual Property,
  Confidentiality, Termination, General)}
```

### 2.2 Rules

- `create_proposal`: `template` an enabled template's name (404 otherwise; blank: the master
  sections, all on). Without the profile's industry and pain points, 417. All 23 sections start
  on. `warnings` lists what the AI left out and "Not priced yet: …" when the modules can't be
  priced (no Item and no service item).
- `save_proposal`, `save_pricing`, `regenerate_*`, `chat_edit`, `price_from_modules`,
  `upload_proposal_image` and `use_library_image` change only a Draft (417 "Create a revision
  instead.") that isn't marked ready (417 "…Reopen it to change it."). `finalise_proposal` with
  `ready` 1 is refused (417, the share blockers joined) while any stands. A save with `modules`
  or `scoping` rebuilds the data sections not edited by hand, re-suggests a suggested timeline and
  reprices the quotation when its lines changed (`proposals.md` §4.5). `sections` replaces all sections (at most 30; an unknown type is 417; a section
  whose text changed is marked `edited`). Payment Terms milestones must add up to 100 (417).
  `modules` replaces the module lines (at most 40); a line whose price wasn't set by hand takes
  the list price again. `letter_head` must be an enabled Letter Head.
- `create_document`: 417 while the type (or one before it) is off, the lead is lost, a document
  before it is still with the client, Draft, declined or expired and not skipped ("…Make this
  once it is accepted, or skip that step first."), `source` isn't the step's `source`, or the
  step is out of order (not the next one) and the person isn't the lead's owner, a head of its
  department or a manager; 409 while the lead has one of that type in play. `warnings` has "Not priced yet: …"
  when a quotation can't be priced from the modules.
- `skip_steps`: 417 without a reason, for a step that isn't the lead's, one already skipped, one
  with the client or decided ("…can't be skipped, only revised."), a made project, a signed UAT,
  the Proposal ("The proposal can't be skipped…"), or a lost lead; 403 for anyone but the lead's owner, a head or a manager. `bring_back_step`:
  417 for a step that isn't skipped, 403 as for skipping.
- `mark_sent_outside`: 417 without the file, for another type, a step already skipped or sent
  outside, one with the client or decided, a file the lead files refuse (type, size, 50 a lead) or
  a lost lead; 403 as for skipping. The lead moves to Proposal Sent when the pipeline is on and it
  is a move forward; the owner is told. Sending the proposal from here later clears it.
- `mark_accepted`: 417 without the note, for another type, a proposal not sent yet ("Send the
  proposal first…"), one already accepted, an older version, one past its validity or its price
  ("…Revise it and send the new version."), or a lost lead; 403 as for skipping. Sent from here,
  the proposal is Accepted with `decided_by_name` the lead's contact (or company), no email,
  `accepted_by_user` the acting user and `acceptance_note` the note; its quotation moves to
  Accepted (or the lead to Closed – Won) and the next document is prepared, as the client's
  Accept does. Sent outside, the step shows Accepted outside (the file kept) and the lead moves to
  Closed – Won when the pipeline is on. Either way the owner is told; neither can be undone.
- `create_proposal`: 417 on a lost lead.
- `save_pricing`, `price_from_modules`: a proposal or a quotation only (417 for an agreement: its
  price is the accepted quotation's, or the accepted proposal's while the proposal is the
  quotation). While the proposal is the quotation a proposal's new quotation starts with the
  default GST, terms, payment terms template and the proposal's validity (the values given win),
  and Send / Share refuse an unpriced proposal ("Price the proposal first."). `chat_edit`: a proposal only.
- `chat_edit`: values outside the choices are ignored; `changes` empty when nothing matched (the
  reply says so).
- `share_proposal` and `send_proposal` are refused (417, the blockers joined) while any blocker
  stands; Share doesn't need an outgoing email account.
- `read_client_website`: http(s) public addresses only, checked on every redirect; a site that
  can't be read is 417 with the reason in the message (`_server_messages`), e.g. "That doesn't
  look like a website…", "Couldn't find the website…", "…took too long to answer".
- Library methods: the roles in "Roles that edit presets and prices" only (403). A Timeline's
  phases must add up to its days; a Payment Terms template's milestones to 100 (417).

## 3. The client's side (no hub involvement)

`/proposal/<token>` (`?preview=1` for drafts, `?print=1` opens the print dialog) and the guest
methods `tbo_smart.api.proposal_page.record_view`, `accept(token, name, email)`,
`decline(token, reason?, name?, email?)` (POST; `accept` takes `designation` too, required to sign
an agreement) and `save_answers(token, answers)` (POST, a BRD's questionnaire, JSON `{question row:
text}`, 60 an hour), `download_pdf(token, preview?)` and
`image(token, file)` (GET), all rate limited: `proposals.md` §5. The hub builds the PDF link from
`preview_url`'s token: `/api/method/tbo_smart.api.proposal_page.download_pdf?token=…` (with
`&preview=1` for a draft).

## 4. Tests

`tbo_smart/tests/test_proposals.py` (`proposals.md` §9) and `test_client_documents.py`
(`client-documents.md` §8) call these methods as the integration
user with `acting_user`.

## Changelog

- **v3.5 (2026-12-26):** the tax on a proposal's price (`proposals.md` §4.1b): `taxes_and_charges`
  in `create_proposal` and `save_proposal`, `tax_templates`, `default_tax` and `day_rate` in the
  options. A quotation's `taxes_and_charges` is "" when it charges no tax.
- **v3.4 (2026-12-26):** a proposal in another currency (`proposals.md` §4.1a): the scoping's
  `currency` and `exchange_rate`, the options' `currencies`, `get_exchange_rate`. A caller that
  changes `currency` sends its prices already in the new one.

- **v3.3 (2026-11-28):** `mark_accepted`: the client accepted the proposal outside its page (by
  email, on a call, a signed copy) and a person records it with how (`client-documents.md` §9.1).
  The step's actions offer `mark_accepted`; a step's status can be **Accepted outside**; a
  proposal carries `accepted_by` (who marked it), `can_mark_accepted`, and `tracking` its
  `accepted_by_user` and `acceptance_note`.

- **v3.2 (2026-11-27):** the Proposal step is never skipped or marked not used (a lead is won
  only once its proposal was sent, `lead-pipeline.md` §2.1): `skip_steps` refuses it, and its
  actions offer `send_outside` (the menu's *Sent outside the system…*) instead of `skip`.
- **v3.1 (2026-11-27):** `mark_sent_outside`: a proposal sent outside the system (made in Word,
  sent by email) recorded with the file that went (`client-documents.md` §9.1); a step's
  `skipped` carries `file` and `file_name`.
- **v3.0 (2026-11-14):** a flexible chain (`client-documents.md` §9.1): `skip_steps`,
  `bring_back_step`; `create_document` takes `lead` (no accepted document before the step) and
  makes a step out of order for the lead's owner, a head or a manager; the chain's steps carry
  `skipped`, `implicit`, `actions`, `source`, `prefill`, `in_order`, `create_refused`, and the
  chain `blocked`, `can_steer`, `note`; `link_project` and `record_uat` work for a project made
  straight from the lead; the proposal's `changes_asked`.
- **v2.9 (2026-10-28):** Content / Digital Marketing leads: their chain is Proposal -> Project
  (`get_document_chain`; `create_document` refuses other types), a new proposal defaults to the
  template "Digital Marketing – 6-month strategy", `get_accepted_proposal`, and `link_project` is now `(lead, project, plan?, proposal?, url?)` and
  takes the accepted strategy proposal; the Chain's `create_project` action carries `source_type` (`lead-pipeline.md` §13).
- **v2.8 (2026-10-20):** the proposal is the quotation: `proposal_is_quotation` in the options,
  `follows` the effective type, the Quotation type refused while it is on; `desk_url` and `taxes` on
  the proposal's quotation; `tbo_proposal` and `url` on the lead's quotations.
- **v2.7 (2026-10-20):** `get_uat_cases`.
- **v2.6 (2026-10-20):** the plan: `get_project_plan`, `link_project`, `record_uat`, the chain's
  Project and UAT steps, `dated` and `delivery` on `Proposal`.
- **v2.5 (2026-10-20):** the SRS: `create_document` makes one; the module's SRS fields in the
  library.
- **v2.4 (2026-10-19):** `finalise_proposal`, `ready_on`; `save_proposal` returns `warnings`
  and makes module and scoping edits flow through; `read_chat_answer`.
- **v2.3 (2026-10-20):** the BRD: `save_questions`, `share_questionnaire`, `send_questionnaire`,
  `apply_answers`, `questionnaire` on `Proposal`, `save_answers` on the client's side.
- **v2.2 (2026-10-19):** `Scoping.companies`; users and companies may be "Unlimited";
  `read_client_website` errors always carry a readable message.
- **v2.1 (2026-10-19):** `create_document`, `get_document_chain`, `documents` on the lead,
  `document_types` in the options, `clause_groups` in the library, the type fields on `Proposal` and `Row`, `start_date`, and
  `accept`'s `designation`.
- **v2.0 (2026-10-19):** the Universal IT Proposal: `get_client_profile`, `read_client_website`,
  `get_requirements_from_lead`, `extract_requirements`, `regenerate_section`,
  `regenerate_proposal`, `change_template`, `chat_edit`, `price_from_modules`, `share_proposal`,
  `use_library_image`, the library methods and `draft_library_module`; `create_proposal` takes
  the scoping, requirements, client profile and chat; `Proposal` gains the profile, scoping,
  requirements, chat, modules, pricing mode, section flags, `share_blockers` and `ai`; one theme
  (Ivory).
- **v1.1 (2026-10-19):** images and the letter head.
- **v1.0 (2026-10-19):** first version.
