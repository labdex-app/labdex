# Sites

A **site** is a part of your infrastructure with its own hosts, networks, integrations and
credentials. A typical setup has two: `home`, behind your own firewall, and `public`, the
machines and DNS records at a cloud provider. One labdex shows both, so a question like
"which Debian hosts still need patching?" has one answer across all of them.

Every inventory has at least one site. After an upgrade everything you had is in `home`, and
with only one site nothing in the UI changes: the site fields and filters appear once you add a
second one.

## What belongs to a site, and what is shared

| Per site | Shared by every site |
| --- | --- |
| Hosts and networks | Areas, zones and the zone policy |
| Integrations, their settings and credentials | Naming rules and fun name pools |
| The DNS records, firewall aliases, Ansible inventory and DHCP reservations generated from them | Features, tags, racks |
| | Custom aliases, users, roles, notification channels |

A host and its networks are always in the same site, and so are a VM and the hypervisor it runs
on. VLAN numbers are unique across the whole inventory for now.

## Adding a site

**Settings › Sites › Site**: a short code (`public`; it's used in selectors and file names), a
name, a colour and a description. The first site in the list is where new hosts and networks go
unless you pick another one; the arrows reorder the list.

With two or more sites:

- the sidebar has a **site switcher**, and the address says which site a page shows (below);
- the host and network forms have a **Site** field, and a host only offers the networks of its site;
- the **Hosts** page has `site:public` in the search box and *Group by › site*.

## One site at a time

Pages that show one site's things live under the site's address, like a tenant:
`/sites/public/hosts` lists the public hosts, `/hosts` the hosts of every site. Picking a site in
the switcher moves the page you're on to that address, and links inside labdex keep it, so the
*Show them* link on the Overview of `/sites/public` opens `/sites/public/hosts`. A bookmark or a
shared link opens the site it names. Labdex remembers the site you used last and opens the
Overview on it.

These pages follow the site: Overview, Inbox (checks and discovery), Hosts, Networks, Services,
Topology, Aliases, DNS, Updates, Agents, Workloads, Changes and Activity. In a site:

- the Overview counts that site's hosts, networks, plans, failed runs and changes;
- checks list the findings of that site's hosts and networks, and the shared ones (custom aliases,
  features); they're always checked on the whole inventory;
- discovery lists what was seen on that site's hosts and in its networks; an address outside every
  network shows in every site;
- plans, runs and integrations are those of the site and those that work for every site (backups);
- Activity lists the changes to that site's hosts, networks and integrations, and to what every
  site shares (zones, features, users, settings).

Zones, naming, features, racks, settings and a single host's or network's page are the same in
every site and have no site in their address.

The API answers the same way under `/api/sites/<site>/…`: `GET /api/sites/public/dns` lists the
public records, `GET /api/sites/home/dashboard` the home Overview. That works for `agents`,
`aliases`, `dashboard`, `discovery`, `dns`, `history`, `hosts`, `integrations`, `jobs`, `lint`,
`nav`, `networks`, `patches`, `search`, `services`, `topology` and `workloads`, for reads only; a
site that doesn't exist answers 404. The older `?site=public` still works on reads.

Addresses from before sites were in the path move by themselves: `/hosts?site=public` opens
`/sites/public/hosts`, and `/sites/<a site that's gone>/hosts` opens `/hosts`.

A site in the address narrows what you see; it never widens it. What a user may see still comes
from their roles (see *Roles* below).

A site can only be deleted when it's empty, and the last site can't be deleted at all.

A site can be **renamed**: type a new code in its form. Its hosts, networks and integrations move
along, and so do `site:` scopes in roles and integration selectors. A name that was only the old
code capitalised (`Home`) follows the new code. A git file at the default path moves from
`labdex/<old>.yaml` to `labdex/<new>.yaml` and syncs there from scratch; delete the old file in the
repository yourself. The webhook URL contains the code, so update it on the git side.

## Integrations work in one site

Every integration has a **Site** (on its page, under *Settings*). It only sees that site: its
hosts, networks, DNS records, aliases and Ansible inventory are built from that site alone. The
home OPNsense never gets a public node's alias and a public DNS provider never gets your home
records.

Backups (and the demo) work for **every site**. A plugin can ask for that in its manifest with
`site: all`; any other new integration starts in the first site.

Plugins can read their site as `self.ctx.site`; `self.ctx.inventory.sites()` lists all of them.

## Shared sites: a mesh across sites

A site marked **Shared** lends its networks to every site: hosts of any site can have an
address in them. Use one for a mesh VPN that connects the others, such as a `global` site with
networks `netbird` and `tailscale`. Each site's outputs (DNS, aliases, inventory) see the
shared networks too; the networks are listed once, in the shared site's own file. A site stays
shared while other sites' hosts use its networks.

A network also has a **role** that says what it is: `lan`, `transit` (between routers),
`loopback`, `wan` (uplinks, public addresses) or `overlay` (a mesh VPN). The role is shown and
exported; it doesn't change what labdex generates.

## Reaching across sites

A site may *reference* another site's objects read-only. A custom alias that lists
`host:srv-vm-oak-01` or `network:contabo` from the public site resolves, for the home firewall,
to that host's addresses or that network's prefixes. That's how a home firewall rule can allow
traffic from the public nodes without the home site owning them.

## Roles

Role scopes and integration selectors understand `site:`: a role bound with `site:public` sees and
edits only public hosts and networks, and `site:home tag:k3s` selects home k3s nodes.

## One file per site in git

Each site's networks and hosts can be kept as a file of its own in a git repository, for example
`labdex/home.yaml` and `labdex/public.yaml`:

```sh
labdex sites                                         # the sites, with their counts
labdex export --site public -o labdex/public.yaml    # that site's networks and hosts
labdex import labdex/public.yaml                     # replaces only the public site
```

A site file starts with `site: public` and holds only `networks:` and `hosts:`. Importing it
replaces that site's networks and hosts and leaves every other site, and everything shared,
alone; a site that doesn't exist yet is created. The whole-inventory export (`labdex export`,
Settings › Backup) lists the sites under `sites:` and gives each host and network outside the
first site a `site:` key.
