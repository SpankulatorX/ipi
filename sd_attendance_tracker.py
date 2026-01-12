#!/usr/bin/env python3
"""
SD Attendance Tracker for Region Örebro
Hämtar protokoll från Meetings Plus och sammanställer närvaro/frånvaro
för Sverigedemokraternas ledamöter i nämnder, beredningar och regionfullmäktige.
"""

import requests
import re
import os
import io
import zipfile
import tempfile
import subprocess
import argparse
import json
from datetime import datetime
from dataclasses import dataclass, field
from typing import Optional
from rich.console import Console
from rich.table import Table
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.panel import Panel

console = Console()

BASE_URL = "https://politiskamoten.regionorebrolan.se"

# Alla nämnder, styrelser och beredningar i Region Örebro
COMMITTEES = [
    ("regionfullmaktige", "Regionfullmäktige"),
    ("regionstyrelsen", "Regionstyrelsen"),
    ("regionstyrelsens-arbetsutskott", "Regionstyrelsens arbetsutskott"),
    ("regionstyrelsens-personalutskott", "Regionstyrelsens personalutskott"),
    ("halso-och-sjukvardsnamnd", "Hälso- och sjukvårdsnämnd"),
    ("halso-och-sjukvardsnamndens-arbetsutskott", "Hälso- och sjukvårdsnämndens arbetsutskott"),
    ("kollektivtrafiknamnd", "Kollektivtrafiknämnd"),
    ("kulturnamnd", "Kulturnämnd"),
    ("folktandvardsnamnd", "Folktandvårdsnämnd"),
    ("patientnamnden", "Patientnämnden"),
    ("servicenamnd", "Servicenämnd"),
    ("regional-tillvaxtnamnd", "Regional tillväxtnämnd"),
    ("gemensam-namnd-for-foretagshalsovard-samt-tolk-och-oversattarservice",
     "Gemensam nämnd för företagshälsovård samt tolk- och översättarservice"),
    ("demokratiberedning", "Demokratiberedning"),
    ("beredning-for-nara-vard", "Beredning för nära vård"),
    ("beredning-for-psykiatri", "Beredning för psykiatri"),
    ("beredning-for-psykiatri-habilitering-och-hjalpmedel",
     "Beredning för psykiatri, habilitering och hjälpmedel"),
    ("beredning-for-somatisk-specialistvard-och-hogspecialiserad-vard",
     "Beredning för somatisk specialistvård och högspecialiserad vård"),
    ("beredning-for-forskning-och-utbildning", "Beredning för forskning och utbildning"),
]


@dataclass
class Meeting:
    """Representerar ett möte"""
    meeting_id: str
    date: str
    committee_slug: str
    committee_name: str
    url: str


@dataclass
class AttendanceRecord:
    """Närvaro för en ledamot på ett möte"""
    name: str
    party: str
    meeting_date: str
    committee_name: str
    present: bool
    partial: bool = False  # Om personen bara deltog i delar av mötet
    paragraphs: str = ""   # Vilka paragrafer personen deltog i


@dataclass
class MemberStats:
    """Statistik för en ledamot"""
    name: str
    total_meetings: int = 0
    present_full: int = 0
    present_partial: int = 0
    absent: int = 0
    committees: dict = field(default_factory=dict)


class SDAttendanceTracker:
    """Huvudklass för att spåra SD-ledamöters närvaro"""

    def __init__(self, cache_dir: Optional[str] = None):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'SD-Attendance-Tracker/1.0 (Region Örebro Analysis)'
        })
        self.cache_dir = cache_dir or tempfile.mkdtemp(prefix="sd_attendance_")
        self.attendance_records: list[AttendanceRecord] = []

    def get_meetings_for_committee(self, committee_slug: str, committee_name: str) -> list[Meeting]:
        """Hämtar alla möten för en nämnd/beredning"""
        meetings = []
        url = f"{BASE_URL}/committees/{committee_slug}"
        today = datetime.now().strftime('%Y-%m-%d')

        try:
            response = self.session.get(url, timeout=30)
            response.raise_for_status()
            html = response.text

            # Hitta alla möteslänkar i HTML:en
            # Format: /committees/regionfullmaktige/mote-2023-06-21
            pattern = rf'/committees/{re.escape(committee_slug)}/mote-(\d{{4}}-\d{{2}}-\d{{2}})'
            matches = re.findall(pattern, html)

            # Hitta också data-content-id för API-anrop
            # HTML-struktur: <span data-content-id="14698">\n<a href="/committees/xxx/mote-YYYY-MM-DD"
            content_pattern = r'data-content-id="(\d+)"[^>]*>[\s\S]*?href="/committees/' + re.escape(committee_slug) + r'/mote-(\d{4}-\d{2}-\d{2})"'
            content_matches = re.findall(content_pattern, html)

            seen_dates = set()
            for content_id, date in content_matches:
                # Filtrera bort framtida möten
                if date not in seen_dates and date <= today:
                    seen_dates.add(date)
                    meetings.append(Meeting(
                        meeting_id=content_id,
                        date=date,
                        committee_slug=committee_slug,
                        committee_name=committee_name,
                        url=f"{BASE_URL}/committees/{committee_slug}/mote-{date}"
                    ))

            # Om vi inte hittade med content_id, använd bara datum
            for date in matches:
                # Filtrera bort framtida möten
                if date not in seen_dates and date <= today:
                    seen_dates.add(date)
                    meetings.append(Meeting(
                        meeting_id="",
                        date=date,
                        committee_slug=committee_slug,
                        committee_name=committee_name,
                        url=f"{BASE_URL}/committees/{committee_slug}/mote-{date}"
                    ))

        except requests.RequestException as e:
            console.print(f"[yellow]Kunde inte hämta möten för {committee_name}: {e}[/yellow]")

        return sorted(meetings, key=lambda m: m.date, reverse=True)

    def get_meeting_id_from_page(self, meeting: Meeting) -> Optional[str]:
        """Hämtar meeting ID från mötessidan om det saknas"""
        if meeting.meeting_id:
            return meeting.meeting_id

        try:
            response = self.session.get(meeting.url, timeout=30)
            response.raise_for_status()

            # Hitta API-anrop för protokoll
            pattern = r'/api/v2\.0/meetings/(\d+)/download/Protocol'
            match = re.search(pattern, response.text)
            if match:
                return match.group(1)
        except requests.RequestException:
            pass

        return None

    def download_protocol(self, meeting: Meeting) -> Optional[str]:
        """Laddar ner protokoll-PDF och extraherar text"""
        meeting_id = self.get_meeting_id_from_page(meeting)
        if not meeting_id:
            return None

        protocol_url = f"{BASE_URL}/api/v2.0/meetings/{meeting_id}/download/Protocol?downloadMode=download"

        try:
            response = self.session.get(protocol_url, timeout=60)
            response.raise_for_status()

            # Protokollet är en ZIP-fil som innehåller PDF
            content = response.content

            # Kontrollera om det är en ZIP-fil
            if content[:2] == b'PK':
                with zipfile.ZipFile(io.BytesIO(content)) as zf:
                    for name in zf.namelist():
                        if name.lower().endswith('.pdf'):
                            pdf_content = zf.read(name)
                            return self._extract_text_from_pdf(pdf_content, meeting)
            elif content[:4] == b'%PDF':
                return self._extract_text_from_pdf(content, meeting)

        except requests.RequestException as e:
            console.print(f"[dim]Kunde inte ladda protokoll för {meeting.date}: {e}[/dim]")
        except zipfile.BadZipFile:
            console.print(f"[dim]Ogiltigt protokollformat för {meeting.date}[/dim]")

        return None

    def _extract_text_from_pdf(self, pdf_content: bytes, meeting: Meeting) -> Optional[str]:
        """Extraherar text från PDF med pdftotext"""
        try:
            # Spara PDF temporärt
            pdf_path = os.path.join(self.cache_dir, f"protocol_{meeting.committee_slug}_{meeting.date}.pdf")
            txt_path = pdf_path.replace('.pdf', '.txt')

            with open(pdf_path, 'wb') as f:
                f.write(pdf_content)

            # Kör pdftotext
            result = subprocess.run(
                ['pdftotext', '-layout', pdf_path, txt_path],
                capture_output=True,
                timeout=30
            )

            if result.returncode == 0 and os.path.exists(txt_path):
                with open(txt_path, 'r', encoding='utf-8', errors='ignore') as f:
                    return f.read()

        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            console.print(f"[dim]Kunde inte extrahera text: {e}[/dim]")

        return None

    def parse_attendance_from_protocol(self, text: str, meeting: Meeting) -> list[AttendanceRecord]:
        """Parsar närvaro från protokolltext"""
        records = []

        if not text:
            return records

        # Ord som INTE är giltiga förnamn - filtrera bort dessa
        INVALID_FIRST_NAMES = {
            'Reservationer', 'Reservation', 'Yrkanden', 'Yrkande',
            'Sammanfattning', 'Beslut', 'Protokoll', 'Bilaga',
            'Ärendet', 'Ärende', 'Motion', 'Motioner', 'Interpellation',
            'Ekonomichef', 'Regiondirektör', 'Ordförande', 'Sekreterare',
            'Från', 'Till', 'Med', 'Vid', 'För', 'Enligt', 'Efter',
            'Beslutsunderlag', 'Bakgrund', 'Förslag', 'Paragrafen',
            'Tjänstgörande', 'Närvarande', 'Frånvarande', 'Övriga',
            'Ledamöter', 'Ersättare', 'Justerande', 'Valkrets'
        }

        # Hitta närvarodelen - sök efter "Företas upprop" och ta allt fram till "Paragrafen är justerad"
        attendance_section = ""

        # Försök hitta uppropsdelen - ta en stor del av texten efter uppropet
        upprop_match = re.search(
            r'Företas upprop.*?Paragrafen är justerad',
            text,
            re.IGNORECASE | re.DOTALL
        )

        if upprop_match:
            attendance_section = upprop_match.group(0)
        else:
            # Försök hitta baserat på "Tjänstgörande" följt av ledamöter
            tjg_match = re.search(
                r'Tjänstgörande\s+ledamöter.*?(?=§\s*\d+\s+[A-ZÅÄÖ]|Sammanträdets\s+avslutning)',
                text,
                re.IGNORECASE | re.DOTALL
            )
            if tjg_match:
                attendance_section = tjg_match.group(0)
            else:
                # Försök hitta baserat på "Valkrets" som indikerar uppropsdelen
                valkrets_match = re.search(
                    r'Valkrets.*?(?=§\s*\d+\s+[A-ZÅÄÖ])',
                    text,
                    re.IGNORECASE | re.DOTALL
                )
                if valkrets_match:
                    attendance_section = valkrets_match.group(0)
                else:
                    # Ta de första 8000 tecken som backup (begränsat för att undvika false positives)
                    attendance_section = text[:8000]

        # Hitta alla SD-ledamöter i närvarodelen
        # Striktare regex: Förnamn Efternamn (SD) - max 4 ord i namnet
        # Efternamnet får INTE sluta på 's' (undvik genitiv som "Murmans")
        sd_pattern = r'(?<![A-ZÅÄÖa-zåäö])([A-ZÅÄÖ][a-zåäö]+(?:\s+[A-ZÅÄÖ][a-zåäö]+){1,3})\s*\(SD\)(?:\s*§§?\s*([\d\-–,\s]+))?'

        seen_names = set()
        for match in re.finditer(sd_pattern, attendance_section):
            name = match.group(1).strip()
            # Normalisera namn - ta bort extra whitespace och radbrytningar
            name = ' '.join(name.split())

            # Dela upp namnet i delar
            name_parts = name.split()

            # Validera namnet
            if len(name_parts) < 2:
                continue  # Måste ha minst förnamn + efternamn

            first_name = name_parts[0]
            last_name = name_parts[-1]

            # Filtrera bort ogiltiga förnamn
            if first_name in INVALID_FIRST_NAMES:
                continue

            # Filtrera bort genitiv-former (namn som slutar på 's' efter ett namn)
            # T.ex. "Jan Murmans" -> ogiltigt, men "Thomas" är OK som förnamn
            if last_name.endswith('s') and len(last_name) > 3:
                # Kolla om det ser ut som genitiv (efternamn som normalt inte slutar på s)
                base_name = last_name[:-1]
                if base_name[0].isupper() and base_name[1:].islower():
                    # Troligtvis genitiv - hoppa över
                    # Men tillåt namn som faktiskt slutar på 's' som "Persson", "Hansson" etc
                    if not any(last_name.endswith(suffix) for suffix in ['sson', 'ssons', 'berg', 'bergs', 'lund', 'lunds', 'ström', 'ströms', 'qvist', 'qvists', 'kvist', 'kvists', 'gren', 'grens', 'man', 'mans']):
                        continue

            # Undvik dubbletter
            if name in seen_names:
                continue
            seen_names.add(name)

            paragraphs = match.group(2).strip() if match.group(2) else ""
            # Rensa paragrafsträngen
            paragraphs = re.sub(r'\s+', ' ', paragraphs).strip()

            # Avgör om personen var delvis närvarande
            partial = bool(paragraphs)

            records.append(AttendanceRecord(
                name=name,
                party="SD",
                meeting_date=meeting.date,
                committee_name=meeting.committee_name,
                present=True,
                partial=partial,
                paragraphs=paragraphs
            ))

        return records

    def check_known_sd_members_absence(self, present_records: list[AttendanceRecord],
                                       meeting: Meeting, known_members: set[str]) -> list[AttendanceRecord]:
        """Lägger till frånvarorekord för kända SD-ledamöter som inte var närvarande"""
        present_names = {r.name for r in present_records}
        absent_records = []

        for member in known_members:
            if member not in present_names:
                absent_records.append(AttendanceRecord(
                    name=member,
                    party="SD",
                    meeting_date=meeting.date,
                    committee_name=meeting.committee_name,
                    present=False
                ))

        return absent_records

    def process_committee(self, committee_slug: str, committee_name: str,
                         year_filter: Optional[int] = None, limit: Optional[int] = None) -> list[AttendanceRecord]:
        """Bearbetar alla möten för en nämnd"""
        records = []
        meetings = self.get_meetings_for_committee(committee_slug, committee_name)

        if year_filter:
            meetings = [m for m in meetings if m.date.startswith(str(year_filter))]

        if limit:
            meetings = meetings[:limit]

        for meeting in meetings:
            text = self.download_protocol(meeting)
            if text:
                meeting_records = self.parse_attendance_from_protocol(text, meeting)
                records.extend(meeting_records)

        return records

    def generate_statistics(self) -> dict[str, MemberStats]:
        """Genererar statistik per ledamot"""
        stats: dict[str, MemberStats] = {}

        for record in self.attendance_records:
            if record.name not in stats:
                stats[record.name] = MemberStats(name=record.name)

            member = stats[record.name]
            member.total_meetings += 1

            if record.present:
                if record.partial:
                    member.present_partial += 1
                else:
                    member.present_full += 1
            else:
                member.absent += 1

            # Spåra per nämnd
            if record.committee_name not in member.committees:
                member.committees[record.committee_name] = {
                    'total': 0, 'present_full': 0, 'present_partial': 0, 'absent': 0
                }

            committee_stats = member.committees[record.committee_name]
            committee_stats['total'] += 1
            if record.present:
                if record.partial:
                    committee_stats['present_partial'] += 1
                else:
                    committee_stats['present_full'] += 1
            else:
                committee_stats['absent'] += 1

        return stats

    def display_results(self, stats: dict[str, MemberStats]):
        """Visar resultat i en fin tabell"""
        if not stats:
            console.print("[yellow]Inga resultat att visa[/yellow]")
            return

        # Huvudtabell med sammanfattning
        table = Table(title="SD-ledamöters närvaro i Region Örebro",
                      style="bold blue", show_lines=True)

        table.add_column("Ledamot", style="bold")
        table.add_column("Möten", justify="center")
        table.add_column("Närvarande", justify="center", style="green")
        table.add_column("Delvis", justify="center", style="yellow")
        table.add_column("Frånvarande", justify="center", style="red")
        table.add_column("Närvarograd", justify="center")

        for name, member in sorted(stats.items()):
            total = member.total_meetings
            if total > 0:
                attendance_rate = ((member.present_full + member.present_partial * 0.5) / total) * 100
                rate_style = "green" if attendance_rate >= 80 else "yellow" if attendance_rate >= 60 else "red"
                rate_str = f"[{rate_style}]{attendance_rate:.1f}%[/{rate_style}]"
            else:
                rate_str = "-"

            table.add_row(
                name,
                str(total),
                str(member.present_full),
                str(member.present_partial),
                str(member.absent),
                rate_str
            )

        console.print(table)

        # Detaljerad statistik per nämnd
        console.print("\n")
        detail_table = Table(title="Närvaro per nämnd/beredning", style="bold cyan")

        detail_table.add_column("Ledamot", style="bold")
        detail_table.add_column("Nämnd/Beredning")
        detail_table.add_column("Möten", justify="center")
        detail_table.add_column("Närvarande", justify="center", style="green")
        detail_table.add_column("Delvis", justify="center", style="yellow")
        detail_table.add_column("Frånvarande", justify="center", style="red")

        for name, member in sorted(stats.items()):
            for committee_name, committee_stats in sorted(member.committees.items()):
                detail_table.add_row(
                    name,
                    committee_name[:40] + "..." if len(committee_name) > 40 else committee_name,
                    str(committee_stats['total']),
                    str(committee_stats['present_full']),
                    str(committee_stats['present_partial']),
                    str(committee_stats['absent'])
                )

        console.print(detail_table)

    def display_meeting_list(self):
        """Visar lista över alla registrerade möten"""
        meetings_by_committee: dict[str, list[AttendanceRecord]] = {}

        for record in self.attendance_records:
            key = f"{record.committee_name} - {record.meeting_date}"
            if key not in meetings_by_committee:
                meetings_by_committee[key] = []
            meetings_by_committee[key].append(record)

        table = Table(title="Analyserade möten", style="bold magenta")
        table.add_column("Möte", style="bold")
        table.add_column("Närvarande SD-ledamöter", justify="center")

        for meeting_key in sorted(meetings_by_committee.keys()):
            records = meetings_by_committee[meeting_key]
            present = [r for r in records if r.present]
            table.add_row(meeting_key, str(len(present)))

        console.print(table)

    def export_to_json(self, filename: str):
        """Exporterar resultat till JSON"""
        stats = self.generate_statistics()

        export_data = {
            'generated': datetime.now().isoformat(),
            'summary': {},
            'meetings': [],
            'detailed_records': []
        }

        for name, member in stats.items():
            export_data['summary'][name] = {
                'total_meetings': member.total_meetings,
                'present_full': member.present_full,
                'present_partial': member.present_partial,
                'absent': member.absent,
                'attendance_rate': ((member.present_full + member.present_partial * 0.5) / member.total_meetings * 100) if member.total_meetings > 0 else 0,
                'committees': member.committees
            }

        for record in self.attendance_records:
            export_data['detailed_records'].append({
                'name': record.name,
                'party': record.party,
                'meeting_date': record.meeting_date,
                'committee': record.committee_name,
                'present': record.present,
                'partial': record.partial,
                'paragraphs': record.paragraphs
            })

        with open(filename, 'w', encoding='utf-8') as f:
            json.dump(export_data, f, ensure_ascii=False, indent=2)

        console.print(f"[green]Resultat exporterade till {filename}[/green]")

    def export_to_csv(self, filename: str):
        """Exporterar resultat till CSV"""
        import csv

        with open(filename, 'w', encoding='utf-8', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(['Ledamot', 'Parti', 'Datum', 'Nämnd/Beredning', 'Närvarande', 'Delvis', 'Paragrafer'])

            for record in sorted(self.attendance_records, key=lambda r: (r.name, r.meeting_date)):
                writer.writerow([
                    record.name,
                    record.party,
                    record.meeting_date,
                    record.committee_name,
                    'Ja' if record.present else 'Nej',
                    'Ja' if record.partial else 'Nej',
                    record.paragraphs
                ])

        console.print(f"[green]Resultat exporterade till {filename}[/green]")

    def run(self, committees: Optional[list[tuple[str, str]]] = None,
            year_filter: Optional[int] = None,
            limit_per_committee: Optional[int] = None):
        """Kör huvudanalys"""
        if committees is None:
            committees = COMMITTEES

        console.print(Panel.fit(
            "[bold blue]SD Attendance Tracker[/bold blue]\n"
            "Analyserar närvaro/frånvaro för Sverigedemokraternas ledamöter\n"
            "i Region Örebros nämnder, beredningar och regionfullmäktige",
            border_style="blue"
        ))

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console
        ) as progress:
            task = progress.add_task("Hämtar mötesdata...", total=len(committees))

            for committee_slug, committee_name in committees:
                progress.update(task, description=f"Analyserar {committee_name}...")

                records = self.process_committee(
                    committee_slug,
                    committee_name,
                    year_filter=year_filter,
                    limit=limit_per_committee
                )
                self.attendance_records.extend(records)

                progress.advance(task)

        # Generera och visa statistik
        stats = self.generate_statistics()
        self.display_results(stats)
        self.display_meeting_list()


def main():
    parser = argparse.ArgumentParser(
        description="Analysera SD-ledamöters närvaro i Region Örebro"
    )
    parser.add_argument('--year', '-y', type=int,
                       help="Filtrera på specifikt år (t.ex. 2023)")
    parser.add_argument('--limit', '-l', type=int, default=5,
                       help="Max antal möten per nämnd att analysera (standard: 5)")
    parser.add_argument('--all', '-a', action='store_true',
                       help="Analysera alla möten (kan ta lång tid)")
    parser.add_argument('--committee', '-c', type=str,
                       help="Analysera endast specifik nämnd (slug, t.ex. 'regionfullmaktige')")
    parser.add_argument('--export-json', type=str, metavar='FILE',
                       help="Exportera resultat till JSON-fil")
    parser.add_argument('--export-csv', type=str, metavar='FILE',
                       help="Exportera resultat till CSV-fil")
    parser.add_argument('--list-committees', action='store_true',
                       help="Lista alla tillgängliga nämnder och beredningar")

    args = parser.parse_args()

    if args.list_committees:
        table = Table(title="Tillgängliga nämnder och beredningar", style="bold blue")
        table.add_column("Slug", style="cyan")
        table.add_column("Namn", style="green")

        for slug, name in COMMITTEES:
            table.add_row(slug, name)

        console.print(table)
        return

    tracker = SDAttendanceTracker()

    # Välj vilka nämnder att analysera
    committees = COMMITTEES
    if args.committee:
        committees = [(slug, name) for slug, name in COMMITTEES if slug == args.committee]
        if not committees:
            console.print(f"[red]Okänd nämnd: {args.committee}[/red]")
            console.print("Använd --list-committees för att se tillgängliga alternativ")
            return

    # Bestäm limit
    limit = None if args.all else args.limit

    # Kör analys
    tracker.run(
        committees=committees,
        year_filter=args.year,
        limit_per_committee=limit
    )

    # Exportera om begärt
    if args.export_json:
        tracker.export_to_json(args.export_json)

    if args.export_csv:
        tracker.export_to_csv(args.export_csv)


if __name__ == "__main__":
    main()
