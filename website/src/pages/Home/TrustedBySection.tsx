import Box from '@cloudscape-design/components/box';
import Carousel from '@cloudscape-design/components/carousel';
import Container from '@cloudscape-design/components/container';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { asset } from '../../asset';
import { highlightTerms } from '../../components/highlightTerms';

const testimonials = [
  {
    name: 'Wah Loon Keng',
    title: 'Sr. AI Engineer',
    company: 'Electronic Arts',
    photo: '/static/quotes/keng.png',
    quote:
      'With dstack, AI researchers at EA can spin up and scale experiments without touching infrastructure. It supports everything from quick prototyping to multi-node training on any cloud.',
  },
  /* Replaced Aleksandr Movchan, kept hidden for reference:
  {
    name: 'Aleksandr Movchan',
    title: 'ML Engineer',
    company: 'Mobius Labs',
    photo: '/static/quotes/movchan.jpg',
    quote:
      'Thanks to dstack, my team can quickly tap into affordable GPUs and streamline our workflows from testing and development to full-scale application deployment.',
  },
  */
  {
    name: 'Konstantin Willeke',
    title: 'AI Researcher',
    company: 'Metamorphic',
    photo: '/static/quotes/konstantin.png',
    quote:
      'Fantastic tool if you have heterogeneous compute across different clusters or clouds. dstack ties it all together behind one interface, so we can run experiments without rethinking our setup.',
  },
  /* Replaced Alvaro Bartolome, kept hidden for reference:
  {
    name: 'Alvaro Bartolome',
    title: 'ML Engineer',
    company: 'Argilla',
    photo: '/static/quotes/alvarobartt.jpg',
    quote:
      "With dstack it's incredibly easy to define a configuration within a repository and run it without worrying about GPU availability. It lets you focus on data and your research.",
  },
  */
  {
    name: 'Dmitry Melikyan',
    title: 'CEO',
    company: 'Graphsignal',
    photo: '/static/quotes/dmitry.jpg',
    quote:
      "dstack gives us a unified layer for GPU development and inference across on-prem systems and GPU clouds. It's one workflow from local experiments to production — no custom orchestration to build or maintain for each environment.",
  },
  {
    name: 'Park Chansung',
    title: 'ML Researcher',
    company: 'ETRI',
    photo: '/static/quotes/chansung.jpg',
    quote:
      'Thanks to dstack, I can effortlessly access the top GPU options across different clouds, saving me time and money while pushing my AI work forward.',
  },
  /* Replaced Eckart Burgwedel, kept hidden for reference:
  {
    name: 'Eckart Burgwedel',
    title: 'CEO',
    company: 'Uberchord',
    photo: '/static/quotes/eckart.png',
    quote:
      'With dstack, running LLMs on a cloud GPU is as easy as running a local Docker container. It combines the ease of Docker with the auto-scaling capabilities of K8S.',
  },
  */
  {
    name: 'Nikita Shupeyko',
    title: 'AI Infra',
    company: 'Toffee',
    photo: '/static/quotes/nikita.jpeg',
    quote:
      "Since we switched to dstack, we've cut the overhead of GPU-cloud orchestration by more than 50%. Running across multiple GPU clouds from a single config also let us reduce our effective GPU spend by 2–3×.",
  },
  {
    name: 'Jon Stevens',
    title: 'CEO',
    company: 'Hot Aisle',
    photo: '/static/quotes/jon.jpeg',
    quote:
      "dstack's advantages over Slurm are clear: it's a modern, ground-up approach to running workloads at scale. If you're choosing an orchestration platform, dstack is the place to start.",
  },
];

// A different order on each page load.
const shuffledTestimonials = testimonials
  .map(testimonial => ({ testimonial, order: Math.random() }))
  .sort((a, b) => a.order - b.order)
  .map(({ testimonial }) => testimonial);

// Social proof: a carousel of customer testimonials shown above the "Get started" section.
export function TrustedBySection() {
  return (
    <section className="docs-section" id="trusted-by">
      <h2>Trusted by AI teams</h2>
      <div className="testimonial-carousel">
        <Carousel
          ariaLabel="Quotes from AI teams"
          autoRotate
          autoRotateInterval={10000}
          i18nStrings={{
            previousButtonAriaLabel: 'Previous quotes',
            nextButtonAriaLabel: 'Next quotes',
            pauseButtonAriaLabel: 'Pause',
            playButtonAriaLabel: 'Play',
            pageIndicatorsAriaLabel: 'Pages',
            pageIndicatorAriaLabel: page => `Page ${page}`,
          }}
          itemsPerPage={[{ items: 1 }, { items: 2, minWidth: 600 }, { items: 3, minWidth: 900 }]}
          items={shuffledTestimonials.map(testimonial => ({
            id: testimonial.name,
            label: testimonial.name,
            content: (
              <Container fitHeight>
                <SpaceBetween size="s">
                  <div className="testimonial-person">
                    <img className="testimonial-photo" src={asset(testimonial.photo)} alt="" />
                    <SpaceBetween size="xxxs">
                      <Box variant="h3" padding="n" className="testimonial-name">{testimonial.name}</Box>
                      <Box variant="small" color="text-body-secondary">
                        {testimonial.title} at {testimonial.company}
                      </Box>
                    </SpaceBetween>
                  </div>
                  <Box variant="p">{highlightTerms(testimonial.quote)}</Box>
                </SpaceBetween>
              </Container>
            ),
          }))}
        />
      </div>
    </section>
  );
}
